"""Check the scope of the List 261 deny rules.

Console Go uses the Python List handler and session sender.
A Review answer uses the Python Review handler and the same sender.
The message command uses the Python Herdr client for pane delivery.
The agents resume command uses that client to send the resume prompt.
Stall watch reads panes with the Python Herdr client and sends through a Claude socket.
The Mac block command runs the CI switch through a Python subprocess.
The prompt hook and prompt recorder use Python to update the ledger and offsets.
Claude applies the deny rules to its tool calls.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Iterator
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
import re
from typing import cast
from unittest import TestCase


SCRIPTS = Path(__file__).resolve().parents[1]
HERDR = "herdr/herdr.py"
SEND = "message/send.py"
SERVE = "review_links/serve.py"
MAC_TEST = "mac_test/mac_test.py"
LEDGER = "lib/prompt_ledger.py"
PROMPT_RECORD = "production/prompt_record.py"
LEDGER_PATH = "~/.local/state/prompt-ledger"
PYTHON = "~/.claude/scripts/lib/py"
DENY_RULES = (
    f"Write({LEDGER_PATH}/**)",
    f"Edit({LEDGER_PATH}/**)",
    "Write(~/.claude*/projects/**/*.jsonl)",
    "Edit(~/.claude*/projects/**/*.jsonl)",
    "Bash(herdr pane send-text*)",
    "Bash(herdr pane send-keys*)",
    "Bash(* herdr pane send-text*)",
    "Bash(* herdr pane send-keys*)",
    "Bash(gh api *actions/variables*)",
)
EXISTING_GH_RULE = "Bash(gh variable *)"

PANE_COMMAND = re.compile(r"\bsend-(?:text|keys)\b")
GH_VARIABLE_SET = re.compile(r"""\bgh[ \t]+variable[ \t]+set\b|["']variable["']\s*,\s*["']set["']""")
LEDGER_LOCATION = re.compile(
    rf"""{re.escape(LEDGER_PATH.removeprefix("~"))}|\bconf\.read\(["']prompt_ledger["']\)"""
)


def matching_rules(tool: str, value: str) -> tuple[str, ...]:
    """Match the Bash prefixes and recursive path globs in this rule set."""
    matches: list[str] = []
    for rule in (*DENY_RULES, EXISTING_GH_RULE):
        rule_tool, _, pattern = rule[:-1].partition("(")
        if tool != rule_tool:
            continue
        if tool == "Bash":
            if fnmatchcase(value, pattern):
                matches.append(rule)
        elif PurePosixPath(value).full_match(pattern):
            matches.append(rule)
    return tuple(matches)


def production_sources() -> Iterator[tuple[str, str]]:
    for path in sorted(SCRIPTS.rglob("*")):
        if path.suffix not in {".py", ".sh", ".zsh"}:
            continue
        relative = path.relative_to(SCRIPTS)
        if (path.name.startswith("test_") or path.stem.endswith(("_test_support", "_fixture"))
                or {"fixtures", "tests", "testdata", "test_data"}.intersection(relative.parts)):
            continue
        if path.is_file():
            yield relative.as_posix(), path.read_text(encoding="utf-8")


def command_sites(pattern: re.Pattern[str]) -> set[str]:
    return {path for path, source in production_sources() if pattern.search(source)}


def python_source(path: str) -> ast.Module:
    return ast.parse((SCRIPTS / path).read_text(encoding="utf-8"), filename=path)


def function(tree: ast.AST, name: str) -> ast.FunctionDef:
    return next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == name)


def calls(tree: ast.AST, target: str) -> list[ast.Call]:
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call) and ast.unparse(node.func) == target]


class DenyRuleReachTests(TestCase):
    def test_delegate_ask_rule_reaches_the_skill_command(self) -> None:
        from scripts.production.delegate import DELEGATE_ASK_RULE
        from scripts.production.stall_watch import PendingTool, delegate_command

        root = SCRIPTS.parent
        guide = (root / "docs/as-built/showrunner-automation.md").read_text(encoding="utf-8")
        skill = (root / "commands/delegate.md").read_text(encoding="utf-8")
        match, = re.finditer(r"^\S+ \S+/delegate\.py --to .+$", skill, flags=re.MULTILINE)
        command = match.group()
        command = command.replace("<agent>", "builds").replace("<exact words>", "go check Mac")
        self.assertEqual(DELEGATE_ASK_RULE, "Bash(*scripts/production/delegate.py*)")
        self.assertIn(f'`"{DELEGATE_ASK_RULE}"`', guide)
        self.assertTrue(fnmatchcase(command, DELEGATE_ASK_RULE[5:-1]))
        pending = PendingTool("toolu_delegate", "Bash", {"command": command}, 0)
        self.assertEqual(delegate_command(pending), (command, "builds"))
        self.assertIsNone(delegate_command(pending._replace(input={"command": f'echo "{command}"'})))

    def test_top_priority_ask_rule_reaches_set_and_clear(self) -> None:
        from scripts.production.stall_watch import TOP_PRIORITY_ASK_RULE

        self.assertEqual(TOP_PRIORITY_ASK_RULE, "Bash(*the_list.py top-priority*--id*)")
        settings = cast(dict[str, dict[str, list[str]]],
                        json.loads((SCRIPTS.parent / "settings.json").read_text(encoding="utf-8")))
        self.assertIn(TOP_PRIORITY_ASK_RULE, settings["permissions"]["ask"])
        glob = TOP_PRIORITY_ASK_RULE[5:-1]
        for prefix in (f"{PYTHON} ~/.claude/scripts/production/",
                       "/home/user/.claude/scripts/lib/py /home/user/.claude/scripts/production/",
                       "env -C /home/user/work scripts/lib/py scripts/production/"):
            command = f"{prefix}the_list.py top-priority"
            with self.subTest(command=command):
                self.assertFalse(fnmatchcase(command, glob))
                self.assertTrue(fnmatchcase(command + ' --id L1 --user-words "Set priority"', glob))
                self.assertTrue(fnmatchcase(command + ' --id L1 --clear --user-words "Clear priority"', glob))

    def test_top_priority_watcher_matches_the_ask_rule(self) -> None:
        from scripts.production.stall_watch import PendingTool, TOP_PRIORITY_ASK_RULE, top_priority_command

        glob = TOP_PRIORITY_ASK_RULE[5:-1]
        continuation = "\\\n"
        for prefix in ("scripts/production/", "python3 scripts/production/",
                       f"{PYTHON} ~/.claude/scripts/production/",
                       "/home/user/.claude/scripts/lib/py /home/user/.claude/scripts/production/",
                       "env -C /home/user/work scripts/lib/py scripts/production/"):
            for ending in ("", " --id=L1 --clear", " --id L1 --user-words 'Set priority'",
                           f" {continuation}  --id L1 --clear --user-words 'Clear priority'"):
                command = f"{prefix}the_list.py top-priority{ending}"
                call = PendingTool("toolu_1", "Bash", {"command": command}, 0)
                with self.subTest(command=command):
                    self.assertEqual(fnmatchcase(command, glob), bool(ending))
                    self.assertEqual(top_priority_command(call), command if fnmatchcase(command, glob) else None)
                    self.assertIsNone(top_priority_command(call._replace(name="Edit")))
        self.assertIsNone(top_priority_command(None))

    def test_top_priority_watcher_requires_the_executable_and_id_option(self) -> None:
        from scripts.production.stall_watch import PendingTool, TOP_PRIORITY_ASK_RULE, top_priority_command

        command = "the_list.py top-priority"
        for shell in (f"printf '%s' '{command} --id L1'", f"echo {command} --id L1",
                      f"python3 -c 'print(\"{command} --id L1\")'", f"{command} --identifier L1",
                      f"{command} --user-words 'Use --id next time'", f"{command}; echo --id L1",
                      f"{command} -- --id L1"):
            with self.subTest(shell=shell):
                self.assertTrue(fnmatchcase(shell, TOP_PRIORITY_ASK_RULE[5:-1]))
                call = PendingTool("toolu_1", "Bash", {"command": shell}, 0)
                self.assertIsNone(top_priority_command(call))

    def test_top_priority_watcher_preserves_quoted_shell_operators(self) -> None:
        from scripts.production.stall_watch import PendingTool, top_priority_command

        prefix = "the_list.py top-priority"
        for words in ("--user-words ';'", '--user-words "||"', r"--user-words \;", "--user-words='a; b'"):
            command = f"{prefix} {words} --id L1"
            with self.subTest(command=command):
                call = PendingTool("toolu_1", "Bash", {"command": command}, 0)
                self.assertEqual(top_priority_command(call), command)
        for operator in (";", "&&", "|", "\n"):
            command = f"{prefix} {operator} echo --id L1"
            with self.subTest(command=command):
                call = PendingTool("toolu_1", "Bash", {"command": command}, 0)
                self.assertIsNone(top_priority_command(call))

    def test_top_priority_watcher_finds_id_after_hash_and_substitution(self) -> None:
        from scripts.production.stall_watch import PendingTool, top_priority_command

        prefix = "the_list.py top-priority"
        for value in ("Priority#1", "$(printf Priority)", '"$(printf \'%s\' "$(printf Priority)")"'):
            command = f"{prefix} --user-words={value} --id L1 --clear"
            with self.subTest(command=command):
                call = PendingTool("toolu_1", "Bash", {"command": command}, 0)
                self.assertEqual(top_priority_command(call), command)
        for words in ("--user-words=Priority#1 # --id L1", "--user-words=$(printf --id L1)"):
            command = f"{prefix} {words}"
            with self.subTest(command=command):
                call = PendingTool("toolu_1", "Bash", {"command": command}, 0)
                self.assertIsNone(top_priority_command(call))

    def test_only_herdr_client_runs_pane_text_and_key_commands(self) -> None:
        self.assertEqual(command_sites(PANE_COMMAND), {HERDR})
        client = python_source(HERDR)
        for method, command in (("answer_question", "send-text"), ("_send_keys", "send-keys")):
            with self.subTest(method=method):
                arguments = [tuple(ast.unparse(arg) for arg in call.args[:2])
                             for call in calls(function(client, method), "self.run")]
                self.assertIn((repr("pane"), repr(command)), arguments)
        self.assertTrue(calls(function(client, "run"), "run_program"))
        self.assertTrue(calls(function(client, "run_program"), "subprocess.run"))

    def test_console_and_agent_routes_use_python_delivery(self) -> None:
        console_sender = (
            ("review_links/change_page.py", "console_words_outcome", "unrouted_alert.message_outcome"),
            ("production/unrouted_alert.py", "message_outcome", "session_send.send_argv"),
            ("production/unrouted_alert.py", "message_outcome", "subprocess.run"),
        )
        routes = {
            "Console Go": (
                (SERVE, "go_post", "list_page.deliver_go"),
                ("review_links/list_page.py", "_deliver_go", "change_page.send_with_retries"),
                *console_sender,
            ),
            "Review answer": (
                (SERVE, "review_post", "self.read_review_save"),
                (SERVE, "read_review_save", "self.save_review"),
                (SERVE, "save_review", "self.deliver_review"),
                (SERVE, "browser_answer", "change_browser.submit"),
                (SERVE, "browser_answer", "change_page.deliver"),
                ("review_links/change_page.py", "send_question", "console_words_outcome"),
                *console_sender,
            ),
            "Message command": ((SEND, "_prompt_pane", "client.prompt"),),
            "Agents resume": (
                ("agents/shutdown.py", "_lifecycle", "stop_resume.resume"),
                ("agents/stop_resume.py", "_start_codex_resume", "client.prompt"),
            ),
            "Stall watch": (
                ("production/stall_watch.py", "tick", "herdr.pane_snapshot"),
                ("production/stall_watch.py", "delivery", "session_send.send_argv"),
                ("production/stall_watch.py", "send_all", "subprocess.Popen"),
                (SEND, "_bound_relay", "unit_lookup.connect_claude_socket"),
            ),
        }
        paths = {path for steps in routes.values() for path, _, _ in steps}
        paths.add("message/session_send.py")
        sources = {path: python_source(path) for path in paths}
        for route, steps in routes.items():
            with self.subTest(route=route):
                for path, scope, target in steps:
                    self.assertTrue(calls(function(sources[path], scope), target), f"{path} {scope} must call {target}")
        for path in (SEND, "agents/stop_resume.py", "production/stall_watch.py"):
            with self.subTest(path=path):
                self.assertTrue(any(
                    isinstance(node, ast.ImportFrom) and node.module == "scripts.herdr"
                    and any(alias.name == "herdr" for alias in node.names)
                    for node in ast.walk(sources[path])
                ))
        sender_source = sources["message/session_send.py"]
        self.assertTrue(any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "with_name" and node.args and ast.unparse(node.args[0]) == repr("send.py")
            for node in ast.walk(sender_source)
        ), "The session sender must invoke send.py.")
        for path in paths:
            self.assertNotIn("herdr pane send-", (SCRIPTS / path).read_text(encoding="utf-8"), path)

    def test_route_commands_match_no_deny_rule(self) -> None:
        commands = {
            "Console Go POST": "curl -d @go-form http://localhost/console/list-go",
            "Review answer POST": "curl -d @answer-form http://localhost/console/review.html",
            "Message command": f"{PYTHON} ~/.claude/scripts/message/send.py --to x --from y --text z",
            "Agents resume": "agents resume x",
            "Stall watch": f"{PYTHON} ~/.claude/scripts/production/stall_watch.py",
            "Mac unblock": f"{PYTHON} ~/.claude/scripts/mac_test/mac_test.py unblock --holder x",
            "Prompt ledger check": f"{PYTHON} ~/.claude/scripts/lib/prompt_ledger.py check",
        }
        for route, command in commands.items():
            with self.subTest(route=route):
                self.assertEqual(matching_rules("Bash", command), ())
        for tool, value, expected in (
            ("Bash", "herdr pane send-text p1 hi", ("Bash(herdr pane send-text*)",)),
            ("Bash", "herdr pane send-keys p1 Enter", ("Bash(herdr pane send-keys*)",)),
            ("Bash", "herdr pane send-keys", ("Bash(herdr pane send-keys*)",)),
            ("Bash", "env herdr pane send-text p1 hi", ("Bash(* herdr pane send-text*)",)),
            ("Bash", "command herdr pane send-keys p1 Enter", ("Bash(* herdr pane send-keys*)",)),
            ("Bash", "gh variable set MACOS_CI --body false --repo hanallc/hana", (EXISTING_GH_RULE,)),
            ("Bash", "gh variable settings", (EXISTING_GH_RULE,)),
            ("Bash", "gh variables", ()),
            ("Bash", "gh api repos/hanallc/hana/actions/variables/MACOS_CI -X PATCH",
             ("Bash(gh api *actions/variables*)",)),
            ("Edit", f"{LEDGER_PATH}/2026-12.jsonl", (f"Edit({LEDGER_PATH}/**)",)),
            ("Write", f"{LEDGER_PATH}/old/2026-12.jsonl", (f"Write({LEDGER_PATH}/**)",)),
            ("Edit", f"{LEDGER_PATH}-backup/2026-12.jsonl", ()),
            ("Edit", "~/.claude1/projects/x/y.jsonl", ("Edit(~/.claude*/projects/**/*.jsonl)",)),
            ("Write", "~/.claude/projects/y.jsonl", ("Write(~/.claude*/projects/**/*.jsonl)",)),
            ("Edit", "~/.claude1/projects/x/y.json", ()),
        ):
            with self.subTest(tool=tool, value=value):
                self.assertEqual(matching_rules(tool, value), expected)

    def test_only_mac_test_sets_the_github_ci_variable(self) -> None:
        self.assertEqual(command_sites(GH_VARIABLE_SET), {MAC_TEST})
        source = python_source(MAC_TEST)
        for method in ("switch_ci_off", "switch_ci_back"):
            with self.subTest(method=method):
                arguments = [tuple(ast.unparse(arg) for arg in call.args[1:3])
                             for call in calls(function(source, method), "run_gh")]
                self.assertIn((repr("variable"), repr("set")), arguments)
        run_gh = function(source, "run_gh")
        self.assertTrue(any(
            call.args and isinstance(argv := call.args[0], ast.List) and argv.elts
            and ast.unparse(argv.elts[0]) == repr("gh")
            for call in calls(run_gh, "subprocess.run")
        ))

    def test_prompt_records_use_the_python_ledger_writer(self) -> None:
        self.assertEqual(command_sites(LEDGER_LOCATION), {LEDGER})
        ledger = python_source(LEDGER)
        self.assertTrue(calls(function(ledger, "append"), "writing"))
        writer = function(function(ledger, "writing"), "write")
        self.assertTrue(calls(writer, "os.write"))
        hook = python_source("hooks/user-prompt-submit-conversation-pause.py")
        self.assertTrue(calls(hook, "prompt_ledger.append"))
        recorder = python_source(PROMPT_RECORD)
        for name in ("record_queued", "_import"):
            with self.subTest(name=name):
                self.assertTrue(calls(function(recorder, name), "prompt_ledger.writing"))
                self.assertTrue(calls(function(recorder, name), "_save"))
        self.assertTrue(calls(function(recorder, "_save"), "atomic_file.write_text_atomic"))
