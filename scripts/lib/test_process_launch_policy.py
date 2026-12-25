"""Require a guardian for isolated launches in tests."""
from __future__ import annotations

import ast
from collections import Counter
from io import BytesIO
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import NamedTuple
import unicodedata
import unittest

from scripts.lib.ast_walk import child_nodes, walk_nodes
from scripts.lib.source_scan_test_support import parse_module, selected_nodes


class LaunchSite(NamedTuple):
    path: str
    scope: str
    call: str


class LaunchException(NamedTuple):
    site: LaunchSite
    reason: str


ALLOWED_LAUNCHES = (
    LaunchException(LaunchSite("agents/test_stop_resume.py", "test_own_empty_pane_executes_the_saved_launch", "os.fork"),
                    "The child inherits the patched exec boundary and the parent reaps it."),
    LaunchException(LaunchSite("build_queue/admission_test_support.py", "kill_socket_server", "os.fork"),
                    "The fixture kills and reaps the bound server to leave its socket inode."),
    LaunchException(LaunchSite("aws_target/aws_cli_host_test_support.py", "main", "os.fork"),
                    "The host forks each request child with its warm imports and reaps it at the request timeout."),
    LaunchException(LaunchSite("build_queue/test_memory_feed.py",
                               "test_a_stopped_test_process_ends_its_shared_chrome_and_keeps_its_profile_in_its_temporary_folder",
                               "subprocess.Popen"),
                    "The holder leads its own group so the test can stop that group or kill the holder and prove Chrome ends."),
    LaunchException(LaunchSite("build_queue/test_kill_action.py", "supervise", "popen"),
                    "The fixture stands in for the production supervisor start, a session leader that the code under test stops."),
    LaunchException(LaunchSite("build_queue/test_queue_place.py", "test_holder_signals_release_and_restore_handlers", "os.fork"),
                    "The parent signals and reaps the holder with its inherited admission fixture."),
    LaunchException(LaunchSite("build_queue/test_queue_place.py", "test_start_window_interrupts_leave_atomic_records_for_the_next_start", "os.fork"),
                    "The parent reaps the holder after interrupting its inherited launch hooks."),
    LaunchException(LaunchSite("build_queue/test_queue_place.py", "test_owner_gone_keeps_a_populated_scope_then_finalizes_once_when_empty", "os.fork"),
                    "The parent reaps the killed holder while its scope remains populated."),
    LaunchException(LaunchSite("build_queue/test_queue_place.py", "assert_scope_survives_holder_death", "os.fork"),
                    "The parent reaps the holder and stops the scope that survives it."),
    LaunchException(LaunchSite("build_queue/test_queue_place.py", "test_holder_death_before_scope_publication_prevents_program_execution", "os.fork"),
                    "The parent kills and reaps the holder at the inherited scope barrier."),
    LaunchException(LaunchSite("build_queue/test_queue_place.py", "test_int_before_scope_publication_stops_the_published_scope_with_a_live_caller", "os.fork"),
                    "The parent signals and reaps the holder at the inherited scope barrier."),
    LaunchException(LaunchSite("copies/remote_test_support.py", "__init__", "os.fork"),
                    "The claim server inherits the warm imports and the client closes and reaps it."),
    LaunchException(LaunchSite("direct/test_board_process_start.py", "test_zombie_leader_matches_for_cleanup_but_is_stale_for_step_records", "subprocess.Popen"),
                    "The test observes the unreaped session leader before killing its group and reaping it."),
    LaunchException(LaunchSite("lint/test_sweep.py", "test_mac_sweep_releases_the_floor_lock_when_the_session_ends", "subprocess.Popen"),
                    "The child leads its own session so the pty is its controlling terminal and its hangup is SIGHUP."),
    LaunchException(LaunchSite("lib/fork_test_support.py", "forked_main", "os.fork"),
                    "The helper runs the test child in the warm interpreter and kills and reaps it at the deadline."),
    LaunchException(LaunchSite("lib/fork_test_support.py", "_fork_session", "os.fork"),
                    "_fork_session kills and reaps the child if startup fails. "
                    + "run_with_descendant_cleanup stops and reaps survivors at the module deadline or exit."),
    LaunchException(LaunchSite("lib/fork_test_support.py", "_fork_session", "os.setsid"),
                    "_fork_session kills and reaps the child if session setup fails. "
                    + "run_with_descendant_cleanup adopts, stops and reaps survivors across sessions."),
    LaunchException(LaunchSite("lib/test_fork_test_support.py", "test_failed_session_start_reaps_the_child_and_closes_the_pipe",
                               "fork_test_support.GroupStreams"),
                    "_fork_session kills and reaps each failed start. The test checks that no child remains."),
    LaunchException(LaunchSite("production/checkpoint_run_test_support.py", "fork_after_merge_gate", "GroupStreams"),
                    "stop_after_merge_gates stops and reaps recorded live gates. "
                    + "run_with_descendant_cleanup stops and reaps survivors even before the fixture records a gate."),
    LaunchException(LaunchSite("lib/test_hang_guard_behavior.py", "test_process_tree_names_an_orphan_that_keeps_a_group_of_the_tree", "subprocess.Popen"),
                    "The tree under test needs this process as the direct parent of the group leader."),
    LaunchException(LaunchSite("lib/test_hang_guard_behavior.py", "test_process_tree_names_an_orphan_that_keeps_a_group_of_the_tree", "subprocess.run"),
                    "The tree under test needs an unrelated group whose leader this process reaps."),
    LaunchException(LaunchSite("lib/stop_injection_test_support.py", "stop_in_child", "os.fork"),
                    "The parent reaps the child that exits at an inherited fault point."),
    LaunchException(LaunchSite("lib/test_process_group.py", "private_child", "subprocess.Popen"),
                    "The test signals an actual session leader and closes its input pipe before reaping it."),
    LaunchException(LaunchSite("lib/test_process_group.py", "test_stop_process_group_sends_no_signal_after_reaping", "subprocess.Popen"),
                    "stop_process_group under test takes this Popen session leader."),
    LaunchException(LaunchSite("lib/test_process_group.py", "test_stop_process_group_sends_both_signals_before_reaping", "subprocess.Popen"),
                    "stop_process_group under test takes this Popen session leader before it is reaped."),
    LaunchException(LaunchSite("message/test_process_test_support.py", "test_cleanup_finds_a_detached_child_before_its_pid_is_recorded", "subprocess.Popen"),
                    "The cleanup under test finds and reaps this raw child without a recorded PID."),
    LaunchException(LaunchSite("message/test_send_delivery.py", "stopped_sender", "os.fork"),
                    "The parent kills and reaps the sender at the inherited delivery checkpoint."),
    LaunchException(LaunchSite("style/test_style_ledger_tickets.py", "test_batch_owner_migration_reruns_after_process_loss_before_version_write", "os.fork"),
                    "The parent reaps the child that exits at the inherited SQLite fault point."),
)


def bare_launches(path: str, tree: ast.Module) -> list[tuple[LaunchSite, int]]:
    calls: list[ast.Call] = []
    os_modules = {"os"}
    os_calls: dict[str, str] = {}
    for node in selected_nodes(tree, {ast.Call, ast.Import, ast.ImportFrom}):
        if isinstance(node, ast.Call):
            calls.append(node)
        elif isinstance(node, ast.Import):
            os_modules.update(alias.asname or alias.name for alias in node.names if alias.name == "os")
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            os_calls.update((alias.asname or alias.name, alias.name) for alias in node.names
                            if alias.name in {"fork", "setsid"})

    launches: list[tuple[LaunchSite, int]] = []
    parents: dict[ast.AST, ast.AST] | None = None
    for call in calls:
        function = call.func
        os_call = ""
        if isinstance(function, ast.Name):
            os_call = os_calls.get(function.id, "")
        elif isinstance(function, ast.Attribute) and isinstance(function.value, ast.Name):
            if function.value.id in os_modules and function.attr in {"fork", "setsid"}:
                os_call = function.attr
        if os_call:
            name = f"os.{os_call}"
        elif any(keyword.arg == "process_group" or (
                keyword.arg == "start_new_session" and isinstance(keyword.value, ast.Constant)
                and keyword.value.value is True) for keyword in call.keywords):
            # Mock expectations and mirror metadata do not start a process.
            if isinstance(function, ast.Attribute) and function.attr in {
                "assert_called_once_with", "assert_called_with", "assert_any_call",
            }:
                continue
            name = ast.unparse(function)
            if name == "copies.mark_mirror":
                continue
        else:
            continue

        if parents is None:
            parents = {child: node for node in walk_nodes(tree) for child in child_nodes(node)}
        scope: ast.AST = call
        while scope in parents and not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = parents[scope]
        function_name = scope.name if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)) else "<module>"
        launches.append((LaunchSite(path, function_name, name), call.lineno))
    return launches


# A keyword can have a comment or a line continuation before its equals sign.
LAUNCH_MARKER = re.compile(r"\b(?:fork|setsid)\b|\b(?:process_group|start_new_session)\s*[=#\\]")


def scans_test_launches(path: Path) -> bool:
    name = path.name
    return (name.startswith("test_") and name.endswith(".py")) or name.endswith("_test_support.py")


def file_launches(path: Path, relative: str, source: bytes | None = None,
                  tree: ast.Module | None = None) -> list[tuple[LaunchSite, int]]:
    if source is None:
        source = path.read_bytes()
    # A coding declaration can change the meaning of the shared UTF-8 text.
    lines = BytesIO(source)
    declared = b"coding" in lines.readline() + lines.readline()
    if tree is None or declared:
        tree = parse_module(source, str(path))
    if not declared:
        # Python normalizes identifiers before it builds the syntax tree.
        text = unicodedata.normalize("NFKC", source.decode("utf-8"))
        if not any(word in text for word in ("fork", "setsid", "process_group", "start_new_session")):
            return []
        if not LAUNCH_MARKER.search(text):
            return []
    return bare_launches(relative, tree)


class LaunchScannerTests(unittest.TestCase):
    def test_launch_exceptions_match_exactly_once(self) -> None:
        launches = [(entry.site, 1) for entry in ALLOWED_LAUNCHES]
        self.assertEqual(launch_failures(launches), [])
        self.assertEqual(len(launch_failures(launches[:-1])), 1)
        self.assertEqual(len(launch_failures(launches + launches[:1])), 1)

    def test_launch_spellings_and_invalid_source(self) -> None:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "test_launch.py"
            for call, expected in (
                ("from os import fork as start; start()", "os.fork"),
                ("import os as system; system.setsid()", "os.setsid"),
                ("os.ｆｏｒｋ()", "os.fork"),
                ("launch(ｐrocess_group=0)", "launch"),
                ("launch(process_group=0)", "launch"),
                ("launch(process_group # group\n =0)", "launch"),
                ("launch(start_new_session \\\n =True)", "launch"),
                ("launch(start_new_session=True)", "launch"),
            ):
                with self.subTest(call=call):
                    _ = path.write_text(call, encoding="utf-8")
                    self.assertEqual(file_launches(path, path.name), [(LaunchSite(path.name, "<module>", expected), 1)])
            _ = path.write_bytes(b"#!/usr/bin/python\n# coding: utf-7\nos.+AGY-ork()")
            self.assertEqual(file_launches(path, path.name), [(LaunchSite(path.name, "<module>", "os.fork"), 3)])
            _ = path.write_text("pass", encoding="utf-8")
            self.assertEqual(file_launches(path, path.name), [])
            _ = path.write_text("if", encoding="utf-8")
            with self.assertRaises(SyntaxError):
                _ = file_launches(path, path.name)


class ProcessLaunchPolicyTests(unittest.TestCase):
    def test_aliases_in_nested_functions(self) -> None:
        tree = ast.parse("def outer():\n    async def inner():\n        spawn()\n        system.setsid()\n"
                         + "from os import fork as spawn\nimport os as system")
        self.assertEqual(bare_launches("fixture.py", tree), [
            (LaunchSite("fixture.py", "inner", "os.fork"), 3),
            (LaunchSite("fixture.py", "inner", "os.setsid"), 4),
        ])


def launch_failures(launches: list[tuple[LaunchSite, int]]) -> list[str]:
    """Consume one exception per site and report every unused exception."""
    allowed = Counter(entry.site for entry in ALLOWED_LAUNCHES)
    failures: list[str] = []
    for site, line in launches:
        if allowed[site]:
            allowed[site] -= 1
        else:
            failures.append(f"scripts/{site.path}:{line}: {site.call} starts an unowned process. "
                            + "Use scripts.lib.process_supervisor.launch in a managed scope.")
    for site, remaining in allowed.items():
        if remaining:
            failures.append(f"scripts/{site.path}: remove the unused exception for {site.scope}: {site.call}.")
    return failures


if __name__ == "__main__":
    _ = unittest.main()
