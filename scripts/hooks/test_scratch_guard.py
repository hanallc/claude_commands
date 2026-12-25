"""The scratch guard refuses a command that makes a new loose folder in ~, /tmp, $TMPDIR, /tmp/claude, ~/rust or the
session root."""

from __future__ import annotations

import importlib
import json
import os
import secrets
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from collections.abc import Callable
from typing import Protocol, TypedDict, cast, override
from unittest import mock
from scripts.lib import session_folder, unit_runs
from scripts.lib.bytecode_test_support import child_bytecode_environment
from scripts.lib.in_process_test_support import call_main
from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production.cli_fixture import process_boundary, process_boundary_for_case


class TempRestore(Protocol):
    def __call__(self, raw: str, *, claude: bool = True) -> None: ...


class RootCache(Protocol):
    def cache_clear(self) -> None: ...


HOOK = Path(__file__).with_name("pre-tool-use-scratch-guard.py")
COPY_GUARD = HOOK.parents[1] / "copies" / "copy_guard.py"
# Without compiled files of the checkout, one bytecode folder serves every hook start in
# this module, so that not each start compiles every imported module again.
BYTECODE = tempfile.TemporaryDirectory(prefix="scratch-guard-bytecode-")
scratch_guard = importlib.import_module(f"scripts.hooks.{HOOK.stem}")
hook_main = cast(Callable[[], None], scratch_guard.main)
remake_session_temp = cast(TempRestore, scratch_guard.remake_session_temp)
session_root_cache = cast(RootCache, scratch_guard.session_root)
configured_roots_cache = cast(RootCache, scratch_guard.configured_roots)


class HookDecision(TypedDict):
    hookEventName: str
    permissionDecision: str
    permissionDecisionReason: str


class HookResponse(TypedDict):
    hookSpecificOutput: HookDecision


class ScratchGuardTests(unittest.TestCase):
    home: Path = Path()
    temp: Path = Path()
    session_root: Path = Path()
    new_root: Path = Path()
    name: str = ""
    build: Path = Path()

    @override
    def setUp(self) -> None:
        base = Path(os.path.realpath(self.enterContext(tempfile.TemporaryDirectory(prefix="scratch-guard-test-"))))
        self.home, self.temp = base / "home", base / "temp"
        self.build = base / "build"
        config = base / "config"
        _ = write_config_fixture(config / "build_folders.conf",
            f"roots.build={self.build}\nroots.build.natedev={self.build}\n"
            + f"roots.workspace={self.home / 'worktrees'}\n")
        # session_root is the former root; new_root is the session root, absent until a test makes it.
        self.session_root, self.new_root = base / "sessions", base / "session"
        self.enterContext(mock.patch.dict(os.environ, {"SESSION_FORMER_ROOT": str(self.session_root),
                                                       "SESSION_TEMP_ROOT": str(self.new_root),
                                                       "CONF_DIR": str(config)}))
        # The home folders a real home holds; a new folder directly in home is refused.
        (self.home / "rust" / "hana").mkdir(parents=True)
        (self.home / "worktrees").mkdir()
        self.temp.mkdir()
        # A name no real folder in /tmp holds, so the real /tmp root judges it as new.
        self.name = f"scratch-guard-{secrets.token_hex(6)}"

    def hook_environment(self, temp: Path | None = None) -> dict[str, str]:
        environment = {key: value for key, value in os.environ.items() if key != "PYTHONDONTWRITEBYTECODE"}
        return {**environment, "HOME": str(self.home), "TMPDIR": str(temp or self.temp),
                **child_bytecode_environment(Path(BYTECODE.name))}

    def call_hook(self, payload: str, temp: Path | None = None) -> subprocess.CompletedProcess[str]:
        environment = self.hook_environment(temp)
        if process_boundary_for_case(self):
            return subprocess.run([str(HOOK)], input=payload, capture_output=True, text=True, check=False,
                                  timeout=TEST_HANG_GUARD_SECS, env=environment)
        # Each native start reads both roots from its own environment.
        session_root_cache.cache_clear()
        configured_roots_cache.cache_clear()
        try:
            return call_main(hook_main, [HOOK], env=environment, input=payload)
        finally:
            session_root_cache.cache_clear()
            configured_roots_cache.cache_clear()

    def run_hook(self, command: str | list[str], cwd: Path | None = None, tool: str = "Bash",
                 temp: Path | None = None) -> str:
        payload = json.dumps({"session_id": "scratch-session", "tool_name": tool, "tool_input": {"command": command},
                              "cwd": str(cwd or self.home)})
        result = self.call_hook(payload, temp)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def assert_refused(self, command: str | list[str], folder: str, cwd: Path | None = None) -> None:
        output = self.run_hook(command, cwd)
        self.assertNotEqual(output, "", command)
        decision = cast(HookResponse, json.loads(output))["hookSpecificOutput"]
        self.assertEqual((decision["hookEventName"], decision["permissionDecision"]), ("PreToolUse", "deny"))
        self.assertIn(f"makes a new loose folder ({folder})", decision["permissionDecisionReason"])
        self.assertIn("scratch.py new [--task", decision["permissionDecisionReason"])

    def assert_allowed(self, command: str | list[str], cwd: Path | None = None, tool: str = "Bash") -> None:
        self.assertEqual(self.run_hook(command, cwd, tool), "", command)

    def write_hook(self, tool: str, key: str, path: Path, temp: Path | None = None) -> str:
        payload = json.dumps({"session_id": "scratch-session", "tool_name": tool,
                              "tool_input": {key: str(path)}, "cwd": str(self.home)})
        result = self.call_hook(payload, temp)
        result.check_returncode()
        return result.stdout

    def recorded_session_folder(self) -> Path:
        """Record a folder of the session root for the input session, and return its path. The folder is not made."""
        folder = self.new_root / "verify"
        self.new_root.mkdir()
        session_folder.write_record(folder, session_folder.FolderRecord(owner="scratch-session",
                                                                        session_id="scratch-session"))
        session_folder.link(self.new_root, "scratch-session", folder)
        return folder

    @process_boundary
    def test_a_write_into_a_new_folder_of_a_root_is_refused_and_rust_scratch_is_a_root(self) -> None:
        rust = self.home / "rust"
        (rust / "scratch" / "old").mkdir(parents=True)
        for tool, key, path, folder in [("Write", "file_path", rust / "loose" / "a.rs", rust / "loose"),
                                        ("NotebookEdit", "notebook_path", rust / "scratch" / "new" / "n.ipynb",
                                         rust / "scratch" / "new")]:
            decision = cast(HookResponse, json.loads(self.write_hook(tool, key, path)))["hookSpecificOutput"]
            self.assertIn(f"makes a new loose folder ({folder})", decision["permissionDecisionReason"])
        for path in (rust / "hana" / "new" / "a.rs", rust / "scratch" / "old" / "a", rust / "notes.md"):
            self.assertEqual(self.write_hook("Write", "file_path", path), "", path)
        self.assert_refused(f"mkdir {rust}/scratch/{self.name}", f"{rust}/scratch/{self.name}")

    def test_manual_checkout_creation_is_refused_under_managed_roots(self) -> None:
        sources = self.home / "worktrees"
        workspace = sources / "hana/demo/change"
        numbered = self.build / "hana/demo/1"
        for path in (workspace, numbered):
            self.assert_refused(f"mkdir -p {path}", str(path))
            self.assert_refused(f"git clone origin {path}", str(path))
            self.assertIn(str(path), self.write_hook("Write", "file_path", path / "README"))
        self.assert_allowed("worktrees.py make hana demo change")

    def test_a_worktree_alias_allows_regular_edits(self) -> None:
        repository = self.home / "rust/hana"
        workspace = self.home / "worktrees/hana/demo/change"
        workspace.parent.mkdir(parents=True)
        environment = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        for command in (("init",), ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                    "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "Fixture"),
                        ("worktree", "add", "--detach", str(workspace))):
            _ = subprocess.run(["git", "-C", str(repository), *command], capture_output=True,
                               check=True, timeout=TEST_HANG_GUARD_SECS, env=environment)
        alias = self.home / "old-worktree"
        alias.symlink_to(workspace, target_is_directory=True)
        self.assert_allowed(f"mkdir -p {alias}/src/sub")
        self.assertEqual(self.write_hook("Write", "file_path", alias / "src/new.rs"), "")
        self.assert_refused(f"git clone origin {alias}/nested", str(workspace / "nested"))

    @process_boundary
    def test_deleted_session_temp_folder_is_restored_for_each_tool(self) -> None:
        folder = self.recorded_session_folder()
        own = folder / "unit" / "tmp"
        for tool, key in (("Bash", "command"), ("Write", "file_path"), ("NotebookEdit", "notebook_path")):
            with self.subTest(tool=tool):
                output = (self.run_hook("pwd", temp=own) if tool == "Bash"
                          else self.write_hook(tool, key, self.home / "notes.md", own))
                self.assertEqual(output, "")
                self.assertTrue(own.is_dir())
                for made in (folder, own):
                    self.assertEqual(stat.S_IMODE(made.stat().st_mode), 0o700)
                self.assertFalse(self.session_root.exists())
                shutil.rmtree(folder)

    def test_existing_session_temp_folder_is_left_as_it_is(self) -> None:
        own = self.recorded_session_folder() / "unit" / "tmp"
        own.mkdir(parents=True, mode=0o750)
        with mock.patch.dict(os.environ, {"TMPDIR": str(own)}), mock.patch.object(Path, "mkdir") as mkdir:
            remake_session_temp(json.dumps({"session_id": "scratch-session"}))
            mkdir.assert_not_called()
        self.assertEqual(stat.S_IMODE(own.stat().st_mode), 0o750)

    def test_a_deleted_session_folder_in_the_session_root_is_made_again(self) -> None:
        own = self.new_root / "verify"
        (self.new_root / ".id").mkdir(parents=True)
        (self.new_root / ".id" / "scratch-session").symlink_to("verify")
        self.assertEqual(self.run_hook("pwd"), "")
        self.assertTrue(own.is_dir())
        self.assertEqual(os.readlink(self.new_root / ".id" / "scratch-session"), "verify")
        self.assertFalse(self.session_root.exists())

    def test_a_new_folder_in_home_or_the_session_root_is_refused(self) -> None:
        (self.new_root / "verify").mkdir(parents=True)
        self.assert_refused("mkdir ~/port-gate-tree-test", str(self.home / "port-gate-tree-test"))
        self.assert_refused("git clone a ~/port-gate-tree-test2", str(self.home / "port-gate-tree-test2"))
        self.assert_refused(f"mkdir {self.new_root}/loose", str(self.new_root / "loose"))
        self.assert_allowed("mkdir ~/rust/hana/notes")
        self.assertEqual(self.run_hook("mktemp -d", temp=self.new_root / "verify"), "")
        other = self.new_root.with_name("other-session")
        with mock.patch.dict(os.environ, {"SESSION_TEMP_ROOT": str(other)}):
            self.assert_refused(f"mkdir {other}/loose", str(other / "loose"))
            self.assert_allowed(f"mkdir {self.new_root}/loose")

    def test_missing_or_bad_session_id_does_not_read_or_create_a_folder(self) -> None:
        bad_ids: tuple[object, ...] = ("", "../other", "/absolute", "a/b", ".", "..", "id\n", None, 1, [])
        payloads = ["{}", "null", "{", *(json.dumps({"session_id": session_id})
                    for session_id in bad_ids)]
        for raw in payloads:
            with self.subTest(raw=raw), mock.patch.object(os, "stat") as read_stat, \
                    mock.patch.object(Path, "mkdir") as mkdir:
                remake_session_temp(raw)
                read_stat.assert_not_called()
                mkdir.assert_not_called()
        self.assertFalse(self.session_root.exists())

    def test_temp_folder_creation_failure_allows_the_tool_call(self) -> None:
        blocked = self.recorded_session_folder() / "unit"
        blocked.parent.mkdir()
        _ = blocked.write_text("a file blocks the unit folder")
        self.assertEqual(self.run_hook("pwd", temp=blocked / "tmp"), "")
        self.assertEqual(blocked.read_text(), "a file blocks the unit folder")

    def test_temp_folder_mkdir_failure_allows_the_tool_call(self) -> None:
        folder = self.recorded_session_folder()
        folder.mkdir()
        with (mock.patch.dict(os.environ, {"TMPDIR": str(folder / "unit" / "tmp")}),
              mock.patch.object(Path, "mkdir", side_effect=PermissionError("no access")) as mkdir):
            remake_session_temp(json.dumps({"session_id": "scratch-session"}))
            mkdir.assert_called_once_with(mode=0o700, exist_ok=True)

    def test_quoted_punctuation_is_data_inside_a_scratch_root(self) -> None:
        for punctuation in ";&|(){}\n":
            for word in ("'" + punctuation + "'", '"' + punctuation + '"',
                         "'" + punctuation * 2 + "'", '"' + punctuation * 2 + '"'):
                with self.subTest(word=word):
                    self.assert_allowed(f"printf '%s\\n' {word} git clone a b", cwd=self.temp)
        for operator in (";", "&&", "|", "\n"):
            with self.subTest(operator=operator):
                self.assert_refused(f"printf x{operator} git clone a b", str(self.temp / "b"), cwd=self.temp)
        self.assert_refused("printf ';';git clone a b", str(self.temp / "b"), cwd=self.temp)

    def test_escaped_punctuation_is_data_inside_a_scratch_root(self) -> None:
        for punctuation in ";&|(){}\n":
            for word in ("\\" + punctuation, ("\\" + punctuation) * 2):
                with self.subTest(word=word):
                    self.assert_allowed(f"printf '%s\\n' {word} git clone a b", cwd=self.temp)

        self.assert_refused("printf \\;;git clone a b", str(self.temp / "b"), cwd=self.temp)

    def test_empty_quoted_words_do_not_start_a_new_command(self) -> None:
        for word in ("''", '""'):
            with self.subTest(word=word):
                self.assert_allowed(f"printf {word} git clone a b", cwd=self.temp)
                self.assert_refused(f"printf {word};git clone a b", str(self.temp / "b"), cwd=self.temp)

    def test_line_continuation_after_a_separator_does_not_hide_a_folder_command(self) -> None:
        folder = self.temp / "new"
        for space in ("", " "):
            for command in (f"mkdir {folder}", f"cp -r source {folder}", f"cargo new {folder}"):
                with self.subTest(space=space, command=command):
                    self.assert_refused("printf x;\\\n" + space + command, str(folder), cwd=self.temp)

    def test_line_continuation_inside_a_command_name_joins_the_word(self) -> None:
        folder = self.temp / "new"
        self.assert_refused(f"mk\\\ndir {folder}", str(folder), cwd=self.temp)
        self.assert_refused(f"\\\nmkdir {folder}", str(folder), cwd=self.temp)

    def test_line_continuation_before_a_folder_argument_is_deleted(self) -> None:
        folder = self.temp / "new"
        self.assert_refused(f"mkdir \\\n{folder}", str(folder), cwd=self.temp)

    def test_double_quotes_delete_a_line_continuation(self) -> None:
        folder = self.temp / "new"
        self.assert_refused(f'"mk\\\ndir" {folder}', str(folder), cwd=self.temp)
        self.assert_refused(f'mkdir "{self.temp}/ne\\\nw"', str(folder), cwd=self.temp)

    def test_single_quotes_keep_a_line_continuation(self) -> None:
        folder = self.temp / "literal\\\nname"
        self.assert_allowed(f"'mk\\\ndir' {self.temp}/new", cwd=self.temp)
        self.assert_refused(f"mkdir '{folder}'", str(folder), cwd=self.temp)
        self.assert_refused(f"printf 'literal\\\ntext';\\\nmkdir {self.temp}/new",
                            str(self.temp / "new"), cwd=self.temp)

    def test_an_escaped_backslash_keeps_the_newline_separator(self) -> None:
        folder = self.temp / "new"
        for count in (1, 2, 4):
            with self.subTest(backslashes=count):
                self.assert_refused("printf x;" + "\\" * count + "\n mkdir " + str(folder),
                                    str(folder), cwd=self.temp)
        self.assert_allowed("printf x;" + "\\" * 3 + "\n mkdir " + str(folder), cwd=self.temp)

    def test_quoted_separator_after_a_line_continuation_remains_data(self) -> None:
        self.assert_allowed(f"printf x \\\n ';' mkdir {self.temp}/new", cwd=self.temp)
        self.assert_refused(f"printf x \\\n ';';\\\nmkdir {self.temp}/new", str(self.temp / "new"), cwd=self.temp)

    def test_each_judged_command_making_a_loose_folder_is_refused(self) -> None:
        tmp, rust = os.path.realpath("/tmp"), self.home / "rust"
        for command, folder in [
            (f"mkdir -p /tmp/{self.name}/sub", f"{tmp}/{self.name}"),
            (f"mkdir -m 755 ~/rust/{self.name}", f"{rust}/{self.name}"),
            (f"cd /tmp && git clone git@github.com:natepiano/{self.name}.git", f"{tmp}/{self.name}"),
            (f"git -C ~/rust/hana worktree add -b x ../{self.name}", f"{rust}/{self.name}"),
            (f"cp -a ~/rust/hana /tmp/{self.name}", f"{tmp}/{self.name}"),
            (f"mv ~/rust/hana /tmp/{self.name}", f"{tmp}/{self.name}"),
            (f"rsync -a --exclude target ~/rust/hana ~/rust/{self.name}", f"{rust}/{self.name}"),
            (f"cargo new --name x /tmp/claude/{self.name}", f"{os.path.realpath('/tmp/claude')}/{self.name}"),
            ("mktemp -d", f"{self.temp}/tmp.XXXXXXXXXX"),
            ("tar -xzf a.tgz -C ~/rust", f"{rust}/(archive entries)"),
            ("git clone x ~/rust/repro/cargo-liner-C54-demo", f"{rust}/repro"),
        ]:
            self.assert_refused(command, folder)

    def test_a_copy_into_an_existing_root_names_the_folder_it_makes(self) -> None:
        self.assert_allowed("cp -r ~/rust/hana ~/rust/")  # hana exists: nothing new
        for command in (f"cp -R hana {self.temp}", f"mv hana/ {self.temp}"):
            self.assert_refused(command, f"{self.temp}/hana", cwd=self.home / "rust")

    def test_task_scratch_scratchpads_run_folders_and_worktrees_are_allowed(self) -> None:
        for command in [
            "mkdir -p /tmp/claude-1000/-home-x/session/scratchpad/copy",
            "mkdir -p /tmp/claude/unit/abc /tmp/claude/delegate/abc /tmp/claude/scratch/run-x",
            f"make_a_worktree hana ~/rust/{self.name}",
            "mkdir -p ~/rust/hana/target/sub",
            "mktemp -d -p /tmp/claude-1000/-home-x/session/scratchpad",
            "tar -czf /tmp/out.tgz -C ~/rust hana",
            f"ssh mac 'mkdir /tmp/{self.name}'",
            f'mkdir "$WORK/{self.name}"',
        ]:
            self.assert_allowed(command)

    def test_repository_creation_under_unit_and_session_roots_is_refused(self) -> None:
        (self.home / "rust" / "hana" / ".git").mkdir()
        for destination in ("/tmp/claude/unit/private-run/dylib_ab/hana",
                            str(self.session_root / "scratch-session" / "dylib_ab" / "hana")):
            for command in (f"git clone ~/rust/hana {destination}",
                            f"git -C ~/rust/hana worktree add {destination}",
                            f"cp -r ~/rust/hana {destination}", f"rsync -a ~/rust/hana/ {destination}"):
                with self.subTest(command=command):
                    output = self.run_hook(command)
                    self.assertNotEqual(output, "")
                    decision = cast(HookResponse, json.loads(output))["hookSpecificOutput"]
                    self.assertEqual(decision["permissionDecision"], "deny")
                    self.assertIn("copies.py run", decision["permissionDecisionReason"])
        self.assert_allowed("mkdir -p /tmp/claude/unit/private-run/data")
        self.assert_allowed("cp ~/rust/hana/file /tmp/claude/unit/private-run/file")

    def test_repository_copy_with_an_equals_target_directory_is_refused(self) -> None:
        (self.home / "rust" / "hana" / ".git").mkdir()
        destination = self.session_root / "scratch-session" / "copy-parent"
        destination.mkdir(parents=True)
        self.assert_refused(f"cp -a --target-directory={destination} ~/rust/hana", f"{destination}/hana")

    def test_rsync_previews_do_not_create_repository_copies(self) -> None:
        (self.home / "rust" / "hana" / ".git").mkdir()
        destination = self.session_root / "scratch-session" / "copy"
        for option in ("--dry-run", "-n", "-an"):
            with self.subTest(option=option):
                self.assert_allowed(f"rsync {option} -a ~/rust/hana/ {destination}")
        self.assert_refused(f"rsync -a ~/rust/hana/ {destination}", str(destination))

    def test_rsync_times_flag_does_not_consume_the_repository_source(self) -> None:
        (self.home / "rust" / "hana" / ".git").mkdir()
        destination = self.session_root / "scratch-session" / "copy"
        self.assert_refused(f"rsync -a -t ~/rust/hana/ {destination}", str(destination))

    def test_rsync_option_values_do_not_enable_a_preview(self) -> None:
        (self.home / "rust" / "hana" / ".git").mkdir()
        destination = self.session_root / "scratch-session" / "copy"
        for option in ("--exclude -n", "--exclude=-n", "--exclude --dry-run", "--include -n",
                       "--filter -n", "--exclude-from -n", "-f -n", "-afn", "-e -n", "-aen"):
            with self.subTest(option=option):
                self.assert_refused(f"rsync -a {option} ~/rust/hana/ {destination}", str(destination))

    def test_rsync_preview_flags_remain_flags_after_option_values(self) -> None:
        (self.home / "rust" / "hana" / ".git").mkdir()
        destination = self.session_root / "scratch-session" / "copy"
        for option in ("--exclude -n --dry-run", "--exclude=-n -an", "-f -n -n", "-afn --dry-run"):
            with self.subTest(option=option):
                self.assert_allowed(f"rsync -a {option} ~/rust/hana/ {destination}")

    def test_words_that_are_data_are_never_judged(self) -> None:
        self.assert_allowed(f"cat <<'EOF' > notes.md\nmkdir /tmp/{self.name}\nEOF\necho done")
        self.assert_allowed(f"git commit -m 'mkdir /tmp/{self.name}'")
        self.assert_allowed(f"# mkdir /tmp/{self.name}\necho done")
        self.assert_refused(f"cat <<-EOF\n\tbody\n\tEOF\nmkdir /tmp/{self.name}", f"{os.path.realpath('/tmp')}/{self.name}")

    def test_codex_argv_and_other_tools(self) -> None:
        self.assert_refused(["bash", "-lc", f"mkdir /tmp/{self.name}"], f"{os.path.realpath('/tmp')}/{self.name}")
        self.assert_allowed(f"mkdir /tmp/{self.name}", tool="apply_patch")

    def test_tmpdir_inside_a_session_scratchpad_is_no_root(self) -> None:
        sandbox = self.temp / "claude-1000"
        sandbox.mkdir()
        self.assertEqual(self.run_hook("mktemp -d", temp=sandbox), "")

    def reason(self, output: str) -> str:
        self.assertNotEqual(output, "")
        return cast(HookResponse, json.loads(output))["hookSpecificOutput"]["permissionDecisionReason"]

    def test_a_new_folder_beside_the_unit_folder_is_refused(self) -> None:
        session = self.new_root / "verify"
        own = session / "unit" / "tmp"
        own.mkdir(parents=True)
        (session / "L12").mkdir()
        folder = session / "notes"
        refused = (f"Refused: this makes a new folder in a session folder ({folder}). No cleanup knows it.\n")
        for command in (f"mkdir {folder}", f"mkdir -p {folder}/a/b", f"cp -r ~/rust/hana {folder}", f"mv ~/rust/hana {folder}",
                        f"mktemp -d {folder}", f"cd {session} && mkdir notes", f"pushd {session}; mkdir notes"):
            with self.subTest(command=command):
                self.assertEqual(self.reason(self.run_hook(command, temp=own)),
                                 refused + "For other files, use $TMPDIR/<name>")
        self.assertIn(refused, self.reason(self.write_hook("Write", "file_path", folder / "a.md")))
        _ = (session / "unit" / unit_runs.STATE_FILE).write_text("{}")
        self.assertEqual(self.reason(self.run_hook(f"mkdir {folder}", temp=own)), refused
                         + "For a phase or an item of a unit, this command makes the folder and prints its path:\n"
                         + "  ~/.claude/scripts/lib/py ~/.claude/scripts/direct/progress_history.py work-folder "
                         + f"--session-dir {session}/unit --phase-id <id>\n"
                         + "For other files, use $TMPDIR/<name>")
        self.assertIn(f"({session}/(archive entries))",
                      self.reason(self.run_hook(f"tar -xf a.tar -C {session}", temp=own)))
        for command in (f"mkdir -p {session}/unit/a {session}/run/a {session}/claude-1000/a",
                        f"cp -r ~/rust/hana {session}/run", f"cp -r ~/rust/hana {session}/claude-1000",
                        f"tar -xf a.tar -C {session}/L12", f"cp $TMPDIR/*.md {session}/", f"cp {own}/*.md {session}/",
                        f"mkdir -p {session}/L12 {session}/L12/a", f"touch {session}/L12/a.log", f"ls {folder}"):
            with self.subTest(command=command):
                self.assertEqual(self.run_hook(command, temp=own), "")
        self.assertEqual(self.run_hook(f"mkdir {folder}", temp=session), "")

    def test_a_new_file_beside_the_unit_folder_is_refused(self) -> None:
        session = self.new_root / "verify"
        own = session / "unit" / "tmp"
        own.mkdir(parents=True)
        path = session / "a.log"
        text = (f"Refused: this makes a new file in a session folder ({path}). No cleanup knows it.\n"
                + "Use $TMPDIR/<name>")
        for command in (f"date > {path}", f"touch {path}", f"cp ~/a {path}", f"cd {session} && date | tee a.log"):
            with self.subTest(command=command):
                self.assertEqual(self.reason(self.run_hook(command, temp=own)), text)
        self.assertEqual(self.reason(self.write_hook("Write", "file_path", path, own)), text)
        self.assertEqual(self.run_hook(f"date > {path}", temp=session), "")
        _ = path.write_text("")
        self.assertEqual(self.run_hook(f"date > {path}", temp=own), "")
        self.assertEqual(self.write_hook("Write", "file_path", path, own), "")

    def test_a_new_file_in_a_shared_temporary_folder_is_refused(self) -> None:
        own = self.new_root / "verify" / "unit" / "tmp"
        for shared in ("/tmp", "/tmp/claude"):
            path, shown = f"{shared}/{self.name}", f"{os.path.realpath(shared)}/{self.name}"
            text = (f"Refused: this makes a new file in a shared temporary folder ({shown}). No cleanup knows it.\n"
                    + "Use $TMPDIR/<name>")
            for command in (f"echo a > {path}", f"echo a >{path}", f"echo a>>{path}", f"make 2> {path}",
                            f"make 2>>{path}", f"make &>{path}", f"echo a >| {path}", f"(date; date)>{path}",
                            f"> {path}", f"date # a\ndate > {path}", f"cat <<EOF > {path}\na\nEOF",
                            f"date | tee -a {path}", f"touch -d now {path}", f"cp -f ~/a {path}",
                            f"mv ~/a {path}", f"mktemp {path}", f"cd {shared} && touch {self.name}",
                            f"(cd {shared}; date > {self.name})", f"env -C {shared} A=1 touch {self.name}",
                            f"for i in 1 2; do touch {path}; done", f"make >& {path}", f"# don't\ntouch {path}",
                            f"[[ -d a ]] && date > {path}", f"mktemp -p{shared} {self.name}",
                            f"cd {shared} && mktemp {self.name}", f"cd {shared}; make & touch {self.name}",
                            f"cd ~ | cat; cd {shared}; touch {self.name}", f"cd $OUT; touch {path}",
                            f"command touch {path}", f"env -u A -C{shared} touch {self.name}",
                            f"ls | (cat); cd {shared}; touch {self.name}", f"args=(); cd {shared}; touch {self.name}",
                            f"ls | {{ cd {shared}; touch {self.name}; }}", f"{{ cd {shared}; }}; touch {self.name}",
                            f"cd {shared}; {{ ls; }} | cat; touch {self.name}", f"if true; then touch {path}; fi",
                            f"cd {shared}; for i in 1 2; do ls; done & touch {self.name}"):
                with self.subTest(command=command):
                    self.assertEqual(self.reason(self.run_hook(command, temp=own)), text)
            for tool, key in (("Write", "file_path"), ("NotebookEdit", "notebook_path")):
                self.assertIn(f"shared temporary folder ({shown})", self.reason(self.write_hook(tool, key, Path(path))))
        # A copy into a folder needs a folder that every machine has.
        for command in (f"cp ~/{self.name} /tmp/", f"cp -t /tmp ~/{self.name}", f"cp -at/tmp ~/{self.name}"):
            with self.subTest(command=command):
                self.assertIn(f"shared temporary folder ({os.path.realpath('/tmp')}/{self.name})",
                              self.reason(self.run_hook(command, temp=own)))
        self.assertIn("Use the folder that this command makes: "
                      + "~/.claude/scripts/lib/py ~/.claude/scripts/lib/scratch.py new",
                      self.reason(self.run_hook(f"touch /tmp/{self.name}")))
        self.assertEqual(self.reason(self.run_hook(f"mkdir /tmp/{self.name} > /tmp/{self.name}.log", temp=own))
                         .count("Refused: "), 2)

    def test_commands_that_make_no_new_shared_file_are_allowed(self) -> None:
        own = self.new_root / "verify" / "unit" / "tmp"
        path = f"/tmp/{self.name}"
        with tempfile.NamedTemporaryFile(dir="/tmp", prefix="scratch-guard-") as present:
            for command in (f"echo a > {present.name}", f"date | tee {present.name}", f"touch {present.name}",
                            f"cat < {path}", f"cat {path}", f"cp {path} ~/a", "make > /dev/null 2>&1",
                            f"date > {path}/a.log", f"date > \"$OUT/{self.name}\"", f"echo 'a > {path}'",
                            f"echo a \\> {path}", f"date # > {path}", f"touch -c {path}", f"mktemp -u {path}",
                            f"cat <<< '> {path}'", f"cat <<'END-1'\na > {path}\nEND-1", f"cat <<\\EOF\na > {path}\nEOF",
                            f"(cd /tmp && ls) > {self.name}", f"a=$(cd /tmp && pwd); date > {self.name}",
                            f"env -C /tmp ls > {self.name}", f"env A=1 cp -uv {present.name} /tmp/", f"mktemp {self.name}.XXXX",
                            f"cp -r ~/rust/hana /tmp/claude-{secrets.randbits(40)}",
                            # Each of these leaves the shell in its folder, or this hook cannot follow it.
                            f"cd /tmp & touch {self.name}", f"cd /tmp && ls & touch {self.name}",
                            f"cd /tmp | touch {self.name}", f"ls |\n cd /tmp; touch {self.name}",
                            f"f() {{ cd /tmp; ls; }}; touch {self.name}", f"function f {{ cd /tmp; }}; touch {self.name}",
                            f"case $x in a) cd /tmp;; b) touch {self.name};; esac", f"cd /tmp; cd -; touch {self.name}",
                            f"if true; then case $x in a) cd /tmp;; b) touch {self.name};; esac; fi",
                            f"{{ cd /tmp && ls; }} | head; touch {self.name}", f"{{ cd /tmp; ls; }} & touch {self.name}",
                            f"ls | while read f; do cd /tmp; done; touch {self.name}", f"cd /tmp & (touch {self.name})",
                            f"pushd -n /tmp; touch {self.name}",
                            "mktemp", "date > $TMPDIR/a", "mkdir ~/rust 2>/dev/null"):
                with self.subTest(command=command):
                    self.assertEqual(self.run_hook(command, temp=own), "")
            self.assertEqual(self.write_hook("Write", "file_path", Path(present.name)), "")
        for command in (f"[[ a > {self.name} ]]", f"(( a > {self.name} ))", f"echo $((a > {self.name}))",
                        "make 2>&1", "make >&2", "touch -mt 202601010000 ~/a", f"pushd ~/rust; date > {self.name}",
                        f"builtin cd ~/rust && touch {self.name}", f"pushd ~/rust; popd; touch {self.name}",
                        f"ls | (cat); cd ~/rust && date > {self.name}"):
            with self.subTest(command=command):
                self.assertEqual(self.run_hook(command, Path("/tmp"), temp=own), "")

    def test_a_session_whose_hooks_get_no_tmpdir_uses_the_recorded_folder(self) -> None:
        folder = self.recorded_session_folder()
        with mock.patch.object(self, "hook_environment", return_value={**self.hook_environment(), "TMPDIR": ""}):
            self.assertEqual(self.run_hook("mktemp"), "")
            self.assertEqual(self.run_hook("mktemp -d"), "")
            self.assertIn("Use $TMPDIR/<name>", self.reason(self.run_hook(f"touch {folder}/a.log")))
            self.assertTrue((folder / "unit" / "tmp").is_dir())

    def test_a_codex_session_with_no_tmpdir_gets_no_recorded_folder(self) -> None:
        # Codex exports no TMPDIR to the shell of its commands.
        folder = self.recorded_session_folder()
        payload = json.dumps({"session_id": "scratch-session"})
        with mock.patch.dict(os.environ, {"TMPDIR": ""}):
            remake_session_temp(payload, claude=False)
            self.assertEqual(os.environ["TMPDIR"], "")
            self.assertTrue(folder.is_dir())
            remake_session_temp(payload)
            self.assertEqual(os.environ["TMPDIR"], str(folder / "unit" / "tmp"))

    @process_boundary
    def test_the_program_that_codex_runs_names_no_recorded_folder(self) -> None:
        _ = self.recorded_session_folder()
        payload = json.dumps({"session_id": "scratch-session", "tool_name": "Bash", "cwd": str(self.home),
                              "tool_input": {"command": f"touch /tmp/{self.name}"}})
        result = subprocess.run([str(COPY_GUARD.parents[1] / "lib" / "py"), str(COPY_GUARD)], input=payload, capture_output=True, text=True, check=False,
                                timeout=TEST_HANG_GUARD_SECS, env={**self.hook_environment(), "TMPDIR": ""})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("scratch.py new", self.reason(result.stdout))


def tearDownModule() -> None:
    BYTECODE.cleanup()


if __name__ == "__main__":
    _ = unittest.main()
