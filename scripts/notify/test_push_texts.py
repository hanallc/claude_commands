"""Approval and delivery-path gates for fixed phone texts."""
from __future__ import annotations

import ast
import importlib
import json
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest import mock

from scripts.message import send, session_send
from scripts.notify import gpu_xid, push_texts, pushover
from scripts.notify.push_texts import ActionTemplate, PushExample, PushText, SessionTemplate
from scripts.notify.user_action import ActionRequired, NO_SESSION_LINE, NoActionRequired, SessionLine
from scripts.production import nightly_schedule


def literal_path(node: ast.expr) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left, right = literal_path(node.left), literal_path(node.right)
        return left.rstrip("/") + "/" + right if right else ""
    if isinstance(node, ast.Call) and node.args and isinstance(node.func, (ast.Name, ast.Attribute)):
        name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr
        if name in ("str", "Path"):
            return literal_path(node.args[0])
    return ""


def literal_delivery_calls(source: str) -> list[int]:
    """Report forbidden routing tokens at their source lines, without following values."""
    broadcast_names = {"broadcast"}
    # A broadcast send counts only once every import has named the broadcast module.
    sends: list[tuple[str, int]] = []
    hits: set[int] = set()
    # One pass reads each node's fields once, for its children and for the append check.
    stack: list[ast.AST] = [ast.parse(source)]
    while stack:
        node = stack.pop()
        fields: list[list[object]] = []
        for _, field in cast(Iterator[tuple[str, object]], ast.iter_fields(node)):
            if isinstance(field, ast.AST):
                stack.append(field)
            elif isinstance(field, list):
                items = cast(list[object], field)
                stack.extend(item for item in items if isinstance(item, ast.AST))
                fields.append(items)
        if isinstance(node, ast.Import):
            broadcast_names.update(alias.asname or alias.name for alias in node.names
                                   if alias.name.rsplit(".", 1)[-1] == "broadcast")
        elif isinstance(node, ast.ImportFrom):
            broadcast_names.update(alias.asname or alias.name for alias in node.names
                                   if alias.name == "broadcast" or (node.module or "").rsplit(".", 1)[-1] == "broadcast")
        if isinstance(node, (ast.List, ast.Tuple, ast.Call)):
            arguments = node.args if isinstance(node, ast.Call) else node.elts
            uses_builder = (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                            and isinstance(node.func.value, ast.Name) and node.func.value.id == "session_send"
                            and node.func.attr == "send_argv")
            command_index = 0 if uses_builder else 2
            if len(arguments) > command_index and literal_path(arguments[command_index]) == "retire":
                continue
            for left, right in zip(arguments, arguments[1:]):
                if literal_path(left) == "--to" and literal_path(right) == "user":
                    hits.add(left.lineno)
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value == "--to=user" or node.value.endswith("notify/pushover.py"):
                hits.add(node.lineno)
        if isinstance(node, (ast.BinOp, ast.Call)) and literal_path(node).endswith("/pushover.py"):
            hits.add(node.lineno)
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.attr == "send" and node.args and literal_path(node.args[0]) == "user"):
            sends.append((node.func.value.id, node.lineno))
        # Keep separately appended routing tokens visible without tracking list contents.
        for statements in fields:
            for left, right in zip(statements, statements[1:]):
                if not isinstance(left, ast.Expr) or not isinstance(right, ast.Expr):
                    continue
                a, b = left.value, right.value
                if (isinstance(a, ast.Call) and isinstance(b, ast.Call)
                        and isinstance(a.func, ast.Attribute) and isinstance(b.func, ast.Attribute)
                        and a.func.attr == b.func.attr == "append"
                        and ast.dump(a.func.value) == ast.dump(b.func.value)
                        and len(a.args) == len(b.args) == 1
                        and literal_path(a.args[0]) == "--to" and literal_path(b.args[0]) == "user"):
                    hits.add(a.lineno)
    hits.update(line for name, line in sends if name in broadcast_names)
    return sorted(hits)


def instruction_phone_sends(source: str) -> list[int]:
    """Find phone commands without a registered template in instruction text."""
    findings: set[int] = set()
    for match in re.finditer(r"```[^\n]*\n([\s\S]*?)```|`([^`\n]+)`", source):
        block = match.group(1) or match.group(2)
        # Join shell continuations before checking each command.
        block = block.replace("\\\n", " ")
        try:
            lexer = shlex.shlex(block, posix=False, punctuation_chars=";\n")
            lexer.whitespace = " \t\r"
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:
            continue
        commands: list[list[str]] = [[]]
        for token in tokens:
            if token and all(c in ";\n" for c in token):
                commands.append([])
            else:
                commands[-1].append(token)
        for command in commands:
            # Remove quotes for comparisons without parsing each token as a new command.
            values = [token.replace('"', "").replace("'", "") for token in command]
            send_positions = [i for i, token in enumerate(values) if token.endswith("send.py")]
            direct_positions = [i for i, token in enumerate(values) if token.endswith("pushover.py")]
            for index in send_positions + direct_positions:
                args = values[index + 1:]
                if args[:1] in (["retire"], ["cancel"]):
                    continue
                is_phone = index in direct_positions or "--to=user" in args or any(
                    left == "--to" and right == "user" for left, right in zip(args, args[1:]))
                # Quoted body text cannot supply a template flag.
                flag_tokens = command[index + 1:]
                registered = "--text-id" in flag_tokens or any(
                    arg.startswith("--text-id=") for arg in flag_tokens)
                if is_phone and not registered:
                    findings.add(source.count("\n", 0, match.start()) + 1)
    return sorted(findings)


def missing_approvals(entries: tuple[PushText, ...], path: Path) -> list[str]:
    approvals = cast(dict[str, dict[str, dict[str, str]]], json.loads(path.read_text()) if path.exists() else {})
    return [f"{entry.id}/{example.name}: run review.py texts --id {entry.id} --approve"
            for entry in entries for example in entry.examples
            if approvals.get(entry.id, {}).get(example.name, {}).get("sha256") != push_texts.fingerprint(entry)]


class PushTextTests(unittest.TestCase):
    def test_login_sitting_examples_name_end_dates_and_steps_as_normal_notes(self) -> None:
        entry = next(entry for entry in push_texts.catalog() if entry.id == "accounts.login_sitting")
        self.assertEqual(entry.sender, "accounts")
        self.assertEqual(entry.need, "note")
        self.assertEqual([example.name for example in entry.examples], ["weekly", "safety"])
        for example in entry.examples:
            with self.subTest(example=example.name):
                push = push_texts.render_entry(entry, example.values)
                self.assertTrue(push.body.startswith("You asked "))
                self.assertIn("login end dates", push.body)
                self.assertIn("Sign out of claude.ai in the browser.", push.body)
                self.assertIn("Sign in as that account.", push.body)
                self.assertIn("run /login in a Claude session on that account.", push.body)
                self.assertEqual(push.message, push.body)

    def entry(self) -> PushText:
        return PushText("test", "test", "decision", "Choose {version}", ActionTemplate("Reply upgrade or wait."),
                        "The check passed on {version}.", (PushExample("typical", {"version": "1.2"}), PushExample("long", {"version": "1.2000"})),
                        purpose="Test.")

    def test_unreachable_mac_catalog_requires_an_action_and_names_the_waiting_tests(self) -> None:
        entries = [entry for entry in push_texts.catalog() if entry.id.startswith("mac_idle.")]
        self.assertEqual([entry.id for entry in entries], ["mac_idle.unreachable"])
        entry = entries[0]
        for example, title in (("one_test", "Mac does not answer; 1 test waits"),
                               ("three_tests", "Mac does not answer; 3 tests wait")):
            with self.subTest(example=example):
                values = next(row.values for row in entry.examples if row.name == example)
                push = push_texts.render_entry(entry, values)
                self.assertEqual(push.action, ActionRequired("Wake the Mac or check its network."))
                self.assertEqual(push.title, title)
                self.assertEqual(push.body, "")
                self.assertEqual(push.message, "Action: Wake the Mac or check its network.")

    def test_hana_screenshot_lock_catalog_has_the_unlock_action(self) -> None:
        entry = next(entry for entry in push_texts.catalog() if entry.id == "hana_shot.mac_locked")
        example, = entry.examples
        self.assertEqual(example.name, "typical")
        push = push_texts.render_entry(entry, example.values)
        self.assertEqual(push.need, "blocked")
        self.assertEqual(push.title, "Mac lock blocks a Hana app screenshot")
        self.assertEqual(push.action, ActionRequired("Unlock the Mac or log in. This clears the alert."))
        self.assertEqual(push.session, SessionLine("phases"))
        self.assertEqual(push.body, "This session needs a screenshot of the Hana app to continue its work.")
        self.assertLessEqual(len(push.phone_message), 150)

    def test_mac_lock_alert_passes_send_validation_with_or_without_an_owner(self) -> None:
        for owner, expected in (("search-type", "search-type"), (" ", "unknown")):
            with self.subTest(owner=owner):
                push = push_texts.render("hana_shot.mac_locked", owner=owner)
                argv = push_texts.user_send_argv(push, key="mac-lock-test")
                options = send.parse([*argv[2:], "--clears-when", "true", "--recipient-key", "user"])
                self.assertEqual(push.values, {"owner": expected})
                self.assertEqual(options.text, f"Session: {expected}\n{push.body}")
                self.assertEqual(options.action, push.action)
                self.assertEqual(options.need, "blocked")

    def test_every_catalog_example_has_current_approval(self) -> None:
        entries = push_texts.catalog()
        self.assertTrue(entries, "push_catalog.ENTRIES must include script and nixos pushes")
        self.assertEqual(missing_approvals(entries, push_texts.REVIEWED_FILE), [])

    def test_manual_quota_examples_report_the_observed_work_state(self) -> None:
        entries = {entry.id: entry for entry in push_texts.catalog()}
        forecast = entries["quota.codex_credits_forecast"]
        example = next(row for row in forecast.examples if row.name == "manual_wait")
        push = push_texts.render_entry(forecast, example.values)
        self.assertEqual(push.title, "codex2 is running on paid credits")
        self.assertEqual(push.body, "2,114 credits left; the run-out time is unknown.")
        self.assertEqual(push.action, NoActionRequired())
        self.assertEqual(push.values["destination"], "When credits run out, workers wait for Codex capacity.")

        refusal = entries["quota.codex_refused"]
        for case, account, outcome in (("manual_wait", "codex1", "The affected work is waiting."),
                                       ("manual_no_workers", "codex2", "Codex workers are paused.")):
            with self.subTest(case=case):
                values = next(row.values for row in refusal.examples if row.name == case)
                push = push_texts.render_entry(refusal, values)
                self.assertEqual(push.title, "Codex work stopped for lack of usage")
                self.assertEqual(push.action, ActionRequired(
                    f"At chatgpt.com/codex/settings/usage, add credits for account {account}."))
                self.assertEqual(push.body,
                    f"Codex hit its usage limit on account {account} and stopped accepting coding jobs. "
                    + f"{outcome} Adding credits lets Codex accept jobs again.")
        self.assertEqual(push_texts.render_entry(refusal, {"account": "codex1"}).body,
            "Codex hit its usage limit on account codex1 and stopped accepting coding jobs. "
            + "Moving those jobs to Claude, the other coding assistant, also failed, so the work is paused. "
            + "Adding credits lets Codex accept jobs again.")

        stay = entries["quota.codex_workers_stay"]
        for case, outcome in (("manual_wait", "workers wait for Codex capacity"),
                              ("manual_no_workers", "Codex workers are paused.")):
            with self.subTest(case=case):
                values = next(row.values for row in stay.examples if row.name == case)
                push = push_texts.render_entry(stay, values)
                self.assertEqual(push.title, f"codex1 is empty; {outcome}")
                self.assertEqual(push.body, "")
                self.assertEqual(push.action, NoActionRequired())

    def test_aws_snapshot_examples_show_the_approved_title_action_and_body(self) -> None:
        entry = next(entry for entry in push_texts.catalog() if entry.id == "aws.snapshot_failed")
        action = "Action: Do the step under For you on the console."
        cases = {
            "permission": (
                "AWS refused a price read",
                "AWS refused the us-east-2 price read, because our AWS setup does not allow it yet. "
                + "The step adds the permission. After 2 hours without the read, "
                + "test runs on AWS can pick a region that costs more.",
            ),
            "regional_permissions": (
                "AWS refused 2 reads",
                "AWS refused the price read in us-east-2, because our AWS setup does not allow it yet. "
                + "AWS refused the Standard quota read in us-west-2, because our AWS setup does not allow it yet. "
                + "The step adds the permission. After 2 hours without the reads, "
                + "test runs on AWS can pick a region that costs more.",
            ),
        }
        self.assertEqual({example.name for example in entry.examples}, set(cases))
        for example in entry.examples:
            with self.subTest(example=example.name):
                title, body = cases[example.name]
                body += "\nFor you: http://console.example:8765/console/?page=for-you"
                push = push_texts.render_entry(entry, example.values)
                self.assertEqual(push.posted_title, title)
                self.assertEqual(push.message, f"{action}\n{body}")
                self.assertEqual(push.phone_message, f"{action}\n\n{body}")

    def test_aws_snapshot_refuses_a_read_without_a_region(self) -> None:
        for failures in ("[]", json.dumps([{"read": "price"}]), json.dumps(["price"])):
            with self.subTest(failures=failures), self.assertRaisesRegex(ValueError, "refused read"):
                _ = push_texts.render("aws.snapshot_failed", failures=failures,
                                      for_you_url="http://console.test:8769/console/?page=for-you")

    def test_aws_snapshot_requires_failures_and_accepts_an_optional_url(self) -> None:
        failures = '[{"region": "us-east-2", "read": "price"}]'
        for values in ({}, {"for_you_url": ""}):
            with self.subTest(values=values):
                push = push_texts.render("aws.snapshot_failed", failures=failures, **values)
                self.assertNotIn("For you:", push.phone_message)
                self.assertIn("us-east-2", push.phone_message)
        with self.assertRaisesRegex(ValueError, "supply failures"):
            _ = push_texts.render("aws.snapshot_failed", for_you_url="http://console.test:8769/console/?page=for-you")

    def test_aws_snapshot_push_uses_the_supplied_for_you_url(self) -> None:
        url = "http://console.test:8769/console/?page=for-you"
        for link in (url, ""):
            with self.subTest(link=link):
                command = [
                    "--text-id", "aws.snapshot_failed",
                    "--value", 'failures=[{"region": "us-east-2", "read": "price"}]',
                ]
                if link:
                    command.extend(("--value", f"for_you_url={link}"))
                push = pushover.parse(command)
                assert push is not None
                if link:
                    self.assertEqual(push["message"].splitlines()[-1], f"For you: {link}")
                else:
                    self.assertNotIn("For you:", push["message"])
                    self.assertTrue(push["message"].endswith("test runs on AWS can pick a region that costs more."))

    def test_every_catalog_example_fits_the_phone_title_and_body_limits(self) -> None:
        for entry in push_texts.catalog():
            for example in entry.examples:
                with self.subTest(id=entry.id, example=example.name):
                    push = push_texts.render_entry(entry, example.values)
                    text = push.phone_message
                    if entry.id == "decision.choices":
                        self.assertLess(len(text), 1024)
                    else:
                        self.assertLess(len(text), 500)
                    # A one-line text posts no title; its line is the message.
                    self.assertLess(len(push.posted_title), 45)

    def test_nightly_not_run_accepts_the_installed_timer_values(self) -> None:
        for reason, action, expected_action in (
                ("GitHub credentials are cold", "In a terminal on natedev, run github-warmup",
                 "Action: In a terminal on natedev, run github-warmup\n"),
                ("fetch failed", "None. The next nightly run tries again.", "")):
            values = {"branch": "main", "time": "03:00 EST", "reason": reason, "action": action}
            with (self.subTest(reason=reason),
                  mock.patch.object(nightly_schedule, "nightly_next_run", return_value="Wed 11-25 00:00 PST")):
                rendered = push_texts.render("nightly.not_run", **values)
            self.assertEqual(rendered.values, values)
            self.assertEqual(rendered.posted_title, "Nightly check did not run")
            self.assertEqual(rendered.message, f"{expected_action}Why: {reason}.\nNext run: Wed 11-25 00:00 PST.")

    def test_decision_argv_carries_the_question_record_path(self) -> None:
        entry = next(entry for entry in push_texts.catalog() if entry.id == "decision.choices")
        push = push_texts.render_entry(entry, entry.examples[0].values)
        argv = push_texts.user_send_argv(push, question="/tmp/question-layout.md")
        self.assertEqual(argv[argv.index("--question") + 1], "/tmp/question-layout.md")

    def test_user_commands_use_the_current_sender_and_preserve_an_explicit_override(self) -> None:
        entry = self.entry()
        push = push_texts.render_entry(entry, entry.examples[0].values)
        with tempfile.TemporaryDirectory() as folder:
            current, override = Path(folder) / "current.py", Path(folder) / "override.py"
            with mock.patch.object(session_send, "SEND_SCRIPT", current):
                default = push_texts.user_send_argv(push)
                explicit = push_texts.user_send_argv(push, send_script=override)
                retired = push_texts.user_retire_argv("sender", "held")
        self.assertEqual(default[:2], [sys.executable, str(current)])
        self.assertEqual(explicit, [sys.executable, str(override), *default[2:]])
        self.assertEqual(retired, [sys.executable, str(current), "retire", "--to", "user", "--from", "sender", "--key", "held"])

    def test_decision_choices_builds_the_approved_rows_and_keeps_structured_values(self) -> None:
        entry = next(entry for entry in push_texts.catalog() if entry.id == "decision.choices")
        push = push_texts.render_entry(entry, entry.examples[0].values)
        self.assertEqual(push.title, "Assembly opening stalls on cable routes")
        self.assertEqual(push.action, ActionRequired("On natedev, reply in the hana terminal: fix now or wait."))
        self.assertIn("Choices:\nFix now: cables-unit makes this small fix, then returns to its hold. Assemblies open without this stall.\nWait: cables-unit remains on hold. The stall remains until its cable work resumes.", push.body)
        self.assertEqual(push.values, entry.examples[0].values)
        self.assertTrue(push_texts.agent_written(push.id))
        self.assertTrue(push_texts.approval_date(push.id))

    def test_decision_choices_refuses_invalid_structured_values(self) -> None:
        entry = next(entry for entry in push_texts.catalog() if entry.id == "decision.choices")
        values = entry.examples[0].values
        cases = ("[]", '[{"label":"Fix now","effect":"Repair."}]',
                 '[{"label":"Fix now","effect":"Repair."},{"label":"fix now","effect":"Wait."}]',
                 '[{"label":"Fix now","effect":""},{"label":"Wait","effect":"Wait."}]', "free body")
        for choices in cases:
            with self.subTest(choices=choices), self.assertRaises(ValueError):
                _ = push_texts.render_entry(entry, values | {"choices": choices})
        with self.assertRaises(ValueError):
            _ = push_texts.render_entry(entry, values | {"recommended_choice": "Other"})
        with self.assertRaises(ValueError):
            _ = push_texts.render_entry(entry, values | {"choice_labels": "injected"})

    def test_decision_values_keep_unit_labels_consistent(self) -> None:
        entry = next(entry for entry in push_texts.catalog() if entry.id == "decision.choices")
        values = entry.examples[0].values | {
            "choices": json.dumps([{"label": "build-unit", "effect": "Repair."}, {"label": "Wait", "effect": "Wait."}]),
            "recommended_choice": "build-unit"}
        push = push_texts.render_entry(entry, values)
        self.assertIn("build-unit: Repair.", push.body)
        self.assertIn("Recommendation: build-unit.", push.body)
        self.assertIn("build-unit or wait", cast(ActionRequired, push.action).text)

    def test_decision_values_refuse_every_line_separator(self) -> None:
        entry = next(entry for entry in push_texts.catalog() if entry.id == "decision.choices")
        for separator in ("\n", "\r", "\u2028", "\u2029", "\u0085", "\v", "\f", "\x1c", "\x1d", "\x1e"):
            for field in entry.examples[0].values:
                if field == "choices":
                    for choice_field in ("label", "effect"):
                        choices = [{"label": "Fix now", "effect": "Repair."}, {"label": "Wait", "effect": "Wait."}]
                        choices[0][choice_field] += separator
                        with self.subTest(field=choice_field, separator=separator), self.assertRaises(ValueError):
                            _ = push_texts.render_entry(entry, entry.examples[0].values | {"choices": json.dumps(choices)})
                else:
                    with self.subTest(field=field, separator=separator), self.assertRaises(ValueError):
                        _ = push_texts.render_entry(entry, entry.examples[0].values | {field: entry.examples[0].values[field] + separator})

    def test_ups_maintenance_alerts_keep_the_approved_text_and_nonurgent_action(self) -> None:
        cases = (
            ("nixos.ups_replace_battery", "natedev UPS battery is worn out",
             "Replace the battery in the natedev UPS.", ""),
            ("nixos.ups_no_contact", "natedev lost contact with its UPS",
             "Check the USB cable between the UPS and natedev.", ""),
        )
        for text_id, title, action, body in cases:
            with self.subTest(id=text_id):
                push = push_texts.render(text_id)
                self.assertEqual((push.sender, push.need, push.title, push.action, push.body),
                                 ("ups", "note", title, ActionRequired(action), body))

    def test_every_gpu_xid_keeps_the_sender_values_and_renders_the_restart_action(self) -> None:
        for code, meaning in gpu_xid.XID_MEANINGS.items():
            with self.subTest(xid=code):
                push = push_texts.render("nixos.gpu_stopped", xid=code, meaning=meaning, time="02:17 EDT")
                self.assertEqual(push.sender, "gpu")
                self.assertEqual(push.need, "decision")
                self.assertEqual(push.title, "natedev GPU stopped")
                self.assertEqual(push.values["xid"], code)
                self.assertEqual(push.values["meaning"], meaning)
                self.assertEqual(push.values["time"], "02:17 EDT")
                self.assertEqual(push.message, "Action: Restart natedev.")

    def test_gpu_xid_command_reports_known_codes_without_extra_output(self) -> None:
        for code, meaning in gpu_xid.XID_MEANINGS.items():
            with self.subTest(xid=code):
                result = subprocess.run([str(Path(gpu_xid.__file__).resolve().parents[1] / "lib" / "py"), str(Path(gpu_xid.__file__)), code],
                                        capture_output=True, text=True, check=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, meaning + "\n")
                self.assertEqual(result.stderr, "")

    def test_gpu_xid_command_refuses_unknown_codes_on_one_line(self) -> None:
        for code, shown in (("999", "'999'"), ("999\nsecond line", "'999\\nsecond line'")):
            with self.subTest(code=code):
                result = subprocess.run([str(Path(gpu_xid.__file__).resolve().parents[1] / "lib" / "py"), str(Path(gpu_xid.__file__)), code],
                                        capture_output=True, text=True, check=False)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr, f"gpu_xid: unknown Xid code: {shown}\n")

    def test_failed_restart_catalog_examples_name_one_session_and_give_one_resume_command(self) -> None:
        entries = {entry.id: entry for entry in push_texts.catalog()}
        self.assertNotIn("shutdown.move_untrusted", entries)
        entry = entries["shutdown.restart_failed"]
        expected = {
            "typical": ("trunk did not start on claude4", "trunk --to claude4"),
            "one_long_name": ("account-migration… did not start on claude3", "account-migration-verification --to claude3"),
            "unnamed": ("A session did not start on codex2", "019b3a40-4250-7000-8000-000000000103 --to codex2"),
        }
        self.assertEqual({example.name for example in entry.examples}, expected.keys())
        for example in entry.examples:
            with self.subTest(example=example.name):
                push = push_texts.render_entry(entry, example.values)
                title, arguments = expected[example.name]
                self.assertEqual(push.title, title)
                self.assertLessEqual(len(push.title), 44)
                self.assertEqual(push.message, f"Action: In the natedev session, run: /agents resume {arguments}")
                self.assertEqual(push.body, "")
                self.assertEqual(push.values, example.values)

        push = push_texts.render_entry(entry, entry.examples[0].values | {"session": "migration review"})
        self.assertEqual(push.title, "migration review did not start on claude4")
        self.assertEqual(push.action, ActionRequired("In the natedev session, run: /agents resume 'migration review' --to claude4"))

    def test_failed_restart_keeps_the_full_account_and_session_in_the_command(self) -> None:
        account = "claude123456789012345678901234"
        identity = "019b3a40-4250-7000-8000-000000000103"
        push = push_texts.render("shutdown.restart_failed", session="", identity=identity, account=account)
        self.assertEqual(push.title, "A session did not start on claude1234567890…")
        self.assertLessEqual(len(push.title), 44)
        self.assertEqual(push.action, ActionRequired(f"In the natedev session, run: /agents resume {identity} --to {account}"))
        push = push_texts.render("shutdown.restart_failed", session="account-migration--verification",
                                 identity=identity, account="claude3")
        self.assertEqual(push.title, "account-migration… did not start on claude3")
        push = push_texts.render("shutdown.restart_failed", session="--help", identity=identity, account="claude 4")
        self.assertEqual(push.action, ActionRequired("In the natedev session, run: /agents resume --to 'claude 4' -- --help"))

    def test_every_catalog_example_keeps_email_addresses_out_of_pushes(self) -> None:
        for entry in push_texts.catalog():
            for example in entry.examples:
                with self.subTest(id=entry.id, example=example.name):
                    push = push_texts.render_entry(entry, example.values)
                    self.assertNotIn("@", push.sender + "\n" + push.title + "\n" + push.message)

    def test_every_catalog_entry_has_a_one_line_purpose(self) -> None:
        for entry in push_texts.catalog():
            with self.subTest(id=entry.id):
                self.assertTrue(entry.purpose.strip())
                self.assertNotIn("\n", entry.purpose)
                self.assertLessEqual(len(entry.purpose), 72)

    def test_purpose_is_not_part_of_the_fingerprint(self) -> None:
        entry = self.entry()
        self.assertEqual(push_texts.fingerprint(entry), push_texts.fingerprint(replace(entry, purpose="Other.")))

    def test_agent_written_is_not_part_of_the_fingerprint(self) -> None:
        entry = self.entry()
        self.assertFalse(entry.agent_written)
        self.assertEqual(push_texts.fingerprint(entry), push_texts.fingerprint(replace(entry, agent_written=True)))

    def test_agent_written_entries_and_nate_approval_are_current(self) -> None:
        self.assertEqual([entry.id for entry in push_texts.catalog() if push_texts.agent_written(entry.id)], ["decision.choices", "alert.blocked", "alert.decision", "nate.adhoc"])
        self.assertFalse(push_texts.agent_written("unknown"))
        self.assertRegex(push_texts.approval_date("nate.adhoc"), r"^\d{4}-\d{2}-\d{2}$")

    def test_listing_prints_one_padded_line_per_entry_sorted_by_id(self) -> None:
        entries = (replace(self.entry(), id="zeta", purpose="Last."), replace(self.entry(), id="a.long_id", purpose="First."))
        self.assertEqual(push_texts.listing(entries), "a.long_id  First.\nzeta       Last.")
        ordered = sorted(push_texts.catalog(), key=lambda entry: entry.id)
        lines = push_texts.listing(push_texts.catalog()).splitlines()
        self.assertEqual([line.split()[0] for line in lines], [entry.id for entry in ordered])
        self.assertEqual(len({line.rindex(entry.purpose) for line, entry in zip(lines, ordered)}), 1)

    def test_shown_prints_the_template_then_its_first_example_as_sent(self) -> None:
        entry = replace(self.entry(), session=SessionTemplate("{version}"))
        push = push_texts.render_entry(entry, {"version": "1.2"})
        self.assertEqual(push_texts.shown(entry),
                         "test  Test.\n\nTemplate:\nTitle: Choose {version}\nSession: {version}\nAction: Reply upgrade or wait.\n\n"
                         + "The check passed on {version}.\n\nExample (typical):\nTitle: Choose 1.2\n" + push.phone_message)

    def test_session_template_renders_before_action_and_body(self) -> None:
        entry = replace(self.entry(), session=SessionTemplate("{version}"))
        push = push_texts.render_entry(entry, {"version": "1.2"})
        self.assertEqual(push.session, SessionLine("1.2"))
        self.assertEqual(push.message, "Session: 1.2\nAction: Reply upgrade or wait.\nThe check passed on 1.2.")

    def test_entry_without_session_keeps_its_existing_message(self) -> None:
        push = push_texts.render_entry(self.entry(), {"version": "1.2"})
        self.assertEqual(push.session, NO_SESSION_LINE)
        self.assertEqual(push.message, "Action: Reply upgrade or wait.\nThe check passed on 1.2.")

    def test_catalog_note_with_header_has_only_its_body(self) -> None:
        entry = replace(self.entry(), need="note", action=push_texts.NoActionNeeded(), header=True)
        module = SimpleNamespace(ENTRIES=(entry,))
        with mock.patch.object(importlib, "import_module", return_value=module):
            push = push_texts.render(entry.id, version="1.2")
        self.assertTrue(push.header)
        self.assertEqual(push.message, "The check passed on 1.2.")

    def test_session_only_placeholder_is_required_and_fingerprinted(self) -> None:
        entry = replace(self.entry(), session=SessionTemplate("{session}"))
        with self.assertRaises(ValueError):
            _ = push_texts.render_entry(entry, {"version": "1.2"})
        values = {"version": "1.2", "session": "Owner"}
        self.assertEqual(push_texts.render_entry(entry, values).session, SessionLine("Owner"))
        entry = replace(entry, examples=(PushExample("typical", values),))
        self.assertNotEqual(push_texts.fingerprint(entry), push_texts.fingerprint(replace(entry, session=SessionTemplate("{session:s}"))))

    def test_nate_adhoc_renders_without_a_header_line(self) -> None:
        push = push_texts.render("nate.adhoc", sender="natedev", title="the /nate skill is ready", description="It is ready now.")
        self.assertEqual(push.title, "natedev the /nate skill is ready")
        self.assertEqual(push.message, "It is ready now.")

    def test_vault_stops_have_no_phone_template(self) -> None:
        self.assertNotIn("vault.stopped", {entry.id for entry in push_texts.catalog()})

    def test_auto_mode_refusal_says_what_happened_and_what_to_type(self) -> None:
        entry = next(entry for entry in push_texts.catalog() if entry.id == "auto_mode.refused")
        self.assertEqual(entry.need, "decision")
        typical, one_with_rule, no_waits = entry.examples
        modules_message = "Session: modules\nAction: On natedev, in the modules pane, type: Go: run the refused commands"
        for example, title, message in (
            (typical, "modules: 2 commands refused; its build waits", modules_message),
            (one_with_rule, "messaging: 1 command refused; its work waits",
             "Session: messaging\nAction: On natedev, in the messaging pane, type: Go: run the refused command"),
            (no_waits, "demo: 1 command refused",
             "Session: demo\nAction: On natedev, in the demo pane, type: Go: run the refused command"),
            (PushExample("long_waits", typical.values | {"waits": "its release waits"}),
             "modules: 2 commands refused", modules_message),
        ):
            with self.subTest(example=example.name):
                push = push_texts.render_entry(entry, example.values)
                self.assertEqual(push.title, title)
                self.assertEqual(push.message, message)
                self.assertEqual(push.values, example.values)

    def test_paid_credits_keeps_the_user_approved_lines(self) -> None:
        entry = next(entry for entry in push_texts.catalog() if entry.id == "quota.paid_credits")
        self.assertEqual(entry.need, "decision")
        push = push_texts.render_entry(entry, entry.examples[0].values)
        self.assertEqual(push.title, "codex2 now spends paid credits: 25,345 left")
        self.assertEqual(push.action, ActionRequired(
            "To stop it, run in a natedev Claude session: /tune accounts codex_credit_accounts none"))
        self.assertEqual(push.body, "")

    def test_paid_credits_queued_keeps_the_agreed_lines(self) -> None:
        entry = next(entry for entry in push_texts.catalog() if entry.id == "quota.paid_credits_queued")
        plain = next(entry for entry in push_texts.catalog() if entry.id == "quota.paid_credits")
        self.assertEqual((entry.action, entry.need, entry.sender), (plain.action, plain.need, plain.sender))
        push = push_texts.render_entry(entry, entry.examples[0].values)
        self.assertEqual(push.title, "codex2 uses credits until move: 25,345 left")
        self.assertEqual(push.action, ActionRequired(
            "To stop it, run in a natedev Claude session: /tune accounts codex_credit_accounts none"))
        self.assertEqual(push.body, "")
        self.assertNotIn("next_reset", entry.body)
        for credits, title in (("1,000,000", "codex2 uses credits until move"),
                               ("unknown", "codex2 uses credits until move"),
                               ("unlimited", "codex2 uses credits until move: no limit")):
            with self.subTest(credits=credits):
                case = push_texts.render_entry(entry, {**entry.examples[0].values, "credits": credits})
                self.assertEqual(case.title, title)
                self.assertEqual(case.action, push.action)
                self.assertEqual(case.body, push.body)

    def test_needs_go_keeps_the_user_approved_lines(self) -> None:
        entry = next(entry for entry in push_texts.catalog() if entry.id == "session.needs_go")
        self.assertEqual(entry.need, "decision")
        for example, title, message in (
            ("typical", "trunk waits for your go", "Session: trunk\n"
             + "Action: Press Go on List item 412: remove arrange_jacks/ from phases/130/files; 140 owns it"),
            ("delete_worktree", "herdr waits for your go", "Session: herdr\n"
             + "Action: Press Go on List item 413: delete the herdr-panes worktree and its branch"),
        ):
            with self.subTest(example=example):
                values = next(case.values for case in entry.examples if case.name == example)
                push = push_texts.render_entry(entry, values)
                self.assertEqual(push.title, title)
                self.assertEqual(push.message, message)

    def test_header_is_fingerprinted_and_cannot_hide_an_action_or_session(self) -> None:
        entry = replace(self.entry(), action=push_texts.NoActionNeeded())
        self.assertNotEqual(push_texts.fingerprint(entry), push_texts.fingerprint(replace(entry, header=False)))
        for hidden in (self.entry(), replace(entry, session=SessionTemplate("{version}"))):
            module = SimpleNamespace(ENTRIES=(replace(hidden, header=False),))
            with (self.subTest(hidden=hidden), mock.patch.object(importlib, "import_module", return_value=module),
                  self.assertRaises(ValueError)):
                _ = push_texts.catalog()

    def one_line_entry(self) -> PushText:
        return PushText("test", "test", "note", "codex1 has {left} left; units work alone next", push_texts.NoActionNeeded(),
                        "", (PushExample("typical", {"left": "1%"}),), purpose="Test.", one_line=True)

    def test_one_line_text_posts_its_line_as_the_message_with_no_title(self) -> None:
        push = push_texts.render_entry(self.one_line_entry(), {"left": "1%"})
        self.assertEqual(push.title, "codex1 has 1% left; units work alone next")
        self.assertEqual(push.posted_title, "")
        self.assertEqual(push.message, "codex1 has 1% left; units work alone next")
        self.assertNotIn("No action needed", push.message)
        self.assertIn("Title: none (the phone shows the app name)\ncodex1 has 1% left",
                      push_texts.shown(self.one_line_entry()))

    def test_one_line_is_fingerprinted_and_cannot_hold_an_action_session_or_body(self) -> None:
        entry = self.one_line_entry()
        with mock.patch.object(importlib, "import_module", return_value=SimpleNamespace(ENTRIES=(entry,))):
            self.assertEqual(push_texts.catalog(), (entry,))
        self.assertNotEqual(push_texts.fingerprint(entry), push_texts.fingerprint(replace(entry, one_line=False)))
        for label, invalid in (("action", replace(entry, action=ActionTemplate("Reply go."))),
                               ("session", replace(entry, session=SessionTemplate("{left}"))),
                               ("body", replace(entry, body="Left: {left}."))):
            module = SimpleNamespace(ENTRIES=(invalid,))
            with (self.subTest(label=label), mock.patch.object(importlib, "import_module", return_value=module),
                  self.assertRaises(ValueError)):
                _ = push_texts.catalog()

    def test_remote_control_push_is_absent_from_catalog_and_approvals(self) -> None:
        removed_id = "shutdown." + "remote_control"
        self.assertNotIn(removed_id, {entry.id for entry in push_texts.catalog()})
        approvals = cast(dict[str, object], json.loads(push_texts.REVIEWED_FILE.read_text()))
        self.assertNotIn(removed_id, approvals)

    def test_template_change_with_same_example_output_invalidates_every_approval(self) -> None:
        entry = self.entry()
        changed = replace(entry, body="The check passed on {version:s}.")
        self.assertEqual(push_texts.render_entry(entry, entry.examples[0].values).body,
                         push_texts.render_entry(changed, changed.examples[0].values).body)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "reviewed.json"
            _ = path.write_text(json.dumps({entry.id: {example.name: {"sha256": push_texts.fingerprint(entry)} for example in entry.examples}}))
            self.assertEqual(missing_approvals((entry,), path), [])
            self.assertEqual(len(missing_approvals((changed,), path)), 2)

    def test_render_rejects_unknown_missing_and_extra_values(self) -> None:
        with mock.patch.object(push_texts, "catalog", return_value=(self.entry(),)):
            for id, values in (("absent", {"version": "1"}), ("test", {}), ("test", {"version": "1", "other": "2"})):
                with self.subTest(id=id, values=values), self.assertRaises(ValueError):
                    _ = push_texts.render(id, **values)

    def test_render_rejects_missing_hidden_values_and_unknown_held_text(self) -> None:
        unknown_held = "The three pushes held while you were away come next."
        cases: tuple[tuple[str, dict[str, str], str], ...] = (
            ("nixos.gpu_stopped", {}, "missing values ['meaning', 'time', 'xid']"),
            ("silence.auto_off", {"sender": "natedev", "held": unknown_held}, f"unknown held value {unknown_held!r}"),
        )
        for text_id, values, error in cases:
            with self.subTest(id=text_id), self.assertRaisesRegex(ValueError, re.escape(error)):
                _ = push_texts.render(text_id, **values)

    def test_missing_catalog_fails_instead_of_appearing_empty_or_unknown(self) -> None:
        with mock.patch.object(importlib, "import_module", side_effect=ModuleNotFoundError("catalog absent", name="push_catalog")):
            with self.assertRaises(ModuleNotFoundError):
                _ = push_texts.catalog()
            with self.assertRaises(ModuleNotFoundError):
                _ = push_texts.render("quota.claude")

    def test_annotated_literal_argv_reports_the_routing_tokens(self) -> None:
        self.assertEqual(literal_delivery_calls('command: list[str] = ["send.py", "--to", "user", "--text", "literal"]\nrun(command)'), [1])

    def test_literal_user_argv_remains_checked_after_list_mutations(self) -> None:
        for mutation in ('command += ["--summary", "title"]',
                         'command.extend(["--summary", "title"])',
                         'command.append("--summary")'):
            with self.subTest(mutation=mutation):
                source = 'command = ["send.py", "--to", "user", "--text", "fixed"]\n' + mutation + '\nsubprocess.run(command)'
                self.assertEqual(literal_delivery_calls(source), [1])
        self.assertEqual(literal_delivery_calls('command = ["send.py"]\ncommand.append("--to")\ncommand.append("user")\nsubprocess.run(command)'), [2])
        self.assertEqual(literal_delivery_calls('command = ["send.py", "--to", "user"]\nalias = command\nalias += ["--summary", "title"]\nsubprocess.run(command)'), [1])
        self.assertEqual(literal_delivery_calls('push = render("good")\npush += ["literal"]\nbroadcast.send("user", push)'), [3])

    def test_literal_routing_tokens_are_found_after_an_alias_crosses_a_branch(self) -> None:
        source = ('command = ["send.py"]\nalias = command\nif ready:\n    pass\n'
                  'alias += ["--to", "user"]\nsubprocess.run(command)')
        self.assertEqual(literal_delivery_calls(source), [5])

    def test_token_gate_checks_call_arguments_equals_flags_paths_and_broadcast_imports(self) -> None:
        for source in ('run("send.py", "--to", "user")',
                       'command = ("send.py", "--to", "user")',
                       'command = ["send.py", "--to=user"]',
                       'path = ROOT / "notify" / "pushover.py"',
                       'path = Path("scripts/notify/pushover.py")'):
            with self.subTest(source=source):
                self.assertEqual(literal_delivery_calls(source), [1])
        for imported, call in (('import broadcast as notices', 'notices.send("user", push)'),
                               ('from production import broadcast as notices', 'notices.send("user", push)'),
                               ('from broadcast import transport as notices', 'notices.send("user", push)')):
            with self.subTest(imported=imported):
                self.assertEqual(literal_delivery_calls(imported + "\n" + call), [2])
        self.assertEqual(literal_delivery_calls('run(user_send_argv(render("good")))'), [])
        self.assertEqual(literal_delivery_calls('other.send("user", "text")'), [])

    def test_shared_sender_builder_exempts_retirement_but_checks_delivery(self) -> None:
        self.assertEqual(literal_delivery_calls(
            'session_send.send_argv("retire", "--to", "user", "--key", "held")'), [])
        self.assertEqual(literal_delivery_calls(
            'session_send.send_argv("--to", "user", "--text", "literal")'), [1])
        self.assertEqual(literal_delivery_calls(
            'other.send_argv("retire", "--to", "user")'), [1])

    def test_rendered_binding_cannot_excuse_a_later_string_or_conditional_string(self) -> None:
        self.assertEqual(literal_delivery_calls('push = render("good")\npush = "literal"\nbroadcast.send("user", "script", push)'), [3])
        self.assertEqual(literal_delivery_calls('push = render_entry(entry, values)\nif condition:\n    push = "literal"\nbroadcast.send("user", "script", push)'), [4])
        self.assertEqual(literal_delivery_calls('push = render("good")\ndef other():\n    push = "literal"\nbroadcast.send("user", push)'), [4])
        self.assertEqual(literal_delivery_calls('push = "literal"\npush = render_entry(entry, values)\nbroadcast.send("user", push)'), [3])
        self.assertEqual(literal_delivery_calls('push = "literal"\nfor item in items:\n    push = render("good")\nbroadcast.send("user", push)'), [4])
        self.assertEqual(literal_delivery_calls('push = render("good")\nfor item in items:\n    broadcast.send("user", push)\n    push = "literal"'), [3])
        self.assertEqual(literal_delivery_calls('push = "literal"\ntry:\n    push = render("good")\nexcept ValueError:\n    pass\nbroadcast.send("user", push)'), [6])

    def test_render_call_does_not_excuse_another_literal_send_in_the_module(self) -> None:
        source = 'push = render("good")\nrun(user_send_argv(push))\nrun(["send.py", "--to", "user", "--text", "literal"])'
        self.assertEqual(literal_delivery_calls(source), [3])
        self.assertEqual(literal_delivery_calls('broadcast.send("user", "literal")'), [1])
        self.assertEqual(literal_delivery_calls('command = ["send.py", "--to", "user"]\nrun(command)\ncommand = user_send_argv(render("good"))\nrun(command)'), [1])
        self.assertEqual(literal_delivery_calls('def deliver(push: RenderedPush):\n    broadcast.send("user", push)'), [2])
        self.assertEqual(literal_delivery_calls('command = ["scripts/notify/pushover.py", "title", "body"]\nrun(command)'), [1])
        self.assertEqual(literal_delivery_calls('run(["python3", str(ROOT / "notify" / "pushover.py"), "title", "body"])'), [1])

    def test_instruction_gate_checks_inline_and_multiline_phone_commands(self) -> None:
        self.assertEqual(instruction_phone_sends('`pushover.py --no-action Title Body`'), [1])
        self.assertEqual(instruction_phone_sends('`send.py --to user --text "use --text-id"`'), [1])
        self.assertEqual(instruction_phone_sends('`send.py --to user --text "--text-id"`'), [1])
        self.assertEqual(instruction_phone_sends('`pushover.py --no-action Title "--text-id"`'), [1])
        self.assertEqual(instruction_phone_sends('`pushover.py --no-action Title "use --text-id"`'), [1])
        self.assertEqual(instruction_phone_sends('`pushover.py --text-id nate.adhoc --value title=x`'), [])
        self.assertEqual(instruction_phone_sends('`send.py --to user --summary "Title" --text "Body"`'), [1])
        self.assertEqual(instruction_phone_sends('```sh\nsend.py --to=user \\\n --text "body"\n```'), [1])
        self.assertEqual(instruction_phone_sends('`send.py --to user --text-id nate.adhoc --value title=x`'), [])
        self.assertEqual(instruction_phone_sends('`send.py retire --to user --from owner --key key`'), [])

    def test_instruction_gate_checks_quoted_user_recipients(self) -> None:
        for recipient in ('"user"', "'user'", '"--to=user"', '--to="user"'):
            target = recipient if "--to" in recipient else f"--to {recipient}"
            with self.subTest(recipient=recipient):
                self.assertEqual(instruction_phone_sends(f'`send.py {target} --text "--text-id"`'), [1])
                self.assertEqual(instruction_phone_sends(f'`send.py {target} --text-id nate.adhoc`'), [])

    def test_instruction_gate_handles_quotes_inside_value_tokens(self) -> None:
        for template, expected in (("", [1]), (" --text-id decision.choices", [])):
            with self.subTest(template=template):
                source = '`send.py --to "user" --value title="User\'s choice"' + template + '`'
                self.assertEqual(instruction_phone_sends(source), expected)

    def test_instruction_gate_checks_quoted_executable_paths(self) -> None:
        for executable, target in (("send.py", "--to user"), ("pushover.py", "--no-action Title")):
            for quote in ('"', "'"):
                path = f"{quote}/a path/{executable}{quote}"
                with self.subTest(executable=executable, quote=quote):
                    self.assertEqual(instruction_phone_sends(f'`{path} {target} "--text-id"`'), [1])
                    self.assertEqual(instruction_phone_sends(f'`{path} {target} --text-id nate.adhoc`'), [])
