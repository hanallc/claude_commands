"""Check staff identity and timer precedence in the status line."""

from __future__ import annotations
from scripts.lib.checkout_test_support import copy_runtime
import json
import os
import shutil
import unittest
from dataclasses import replace
from pathlib import Path
from typing import final
from scripts.production import session_labels, staff
from scripts.agents import remote
from scripts.statusline.statusline_test_support import (
    limits,
    ANSI, CONSOLE_HOST_SHELL, ContextWindow, OWNER, PROGRAM, RoleFixture, SHELLS, UNIT, WORKER,
)


@final
class RoleTests(RoleFixture):
    def test_missing_damaged_and_wrong_schema_staff_render_without_environment_fallback(self) -> None:
        for text in ("", "{", "[]", '{"schema":3,"rows":[]}', '{"schema":1,"rows":[42]}',
                     json.dumps({"schema": 2, "rows": [{**UNIT.to_json(), "worktree": "bad"}]}),
                     json.dumps({"schema": 2, "rows": [{**OWNER.to_json(), "doc": {"state": "live"}}]})):
            path = self.write_staff()
            _ = path.write_text(text, encoding="utf-8")
            for shell in SHELLS:
                if shell == "zsh" and text not in ("{", '{"schema":1,"rows":[42]}'):
                    continue
                with self.subTest(text=text, shell=shell):
                    lines = self.command_lines({"model": {"display_name": "Opus"}}, shell=shell,
                                               SHOWRUNNER_UNIT="stale", UNIT_TEAM_ROLE="impl")
                    self.assertEqual(lines, ["unassigned | ~", "Opus", "For you: Unavailable"])
        path.unlink()
        self.assertEqual(self.first_line(SHOWRUNNER_UNIT="stale"), "unassigned | ~")

    def test_missing_parent_keeps_the_unit_role_without_inventing_a_parent_name(self) -> None:
        _ = self.write_staff(UNIT)
        self.assertEqual(ANSI.sub("", self.command_lines({"session_id": UNIT.id})[0]), "trunk unit | ~")

    def test_staff_file_override_is_the_same_as_the_python_reader(self) -> None:
        path = self.write_staff(OWNER, UNIT)
        moved = self.home / "moved-staff.json"
        _ = path.rename(moved)
        self.assertEqual(ANSI.sub("", self.command_lines({"session_id": UNIT.id}, STAFF_FILE=str(moved))[0]),
                         "trunk unit for show | ~")

    def test_jq_and_queue_reader_agree_on_identity_unique_names_and_ambiguity(self) -> None:
        other = staff.StaffRow(staff.StaffId("9ac86c12-2241-576a-ba84-431dc42bb778"), "showrunner", "other", staff.StaffRoot(), current_session=staff.StaffId("9ac86c12-2241-576a-ba84-431dc42bb778"))
        duplicate = staff.StaffRow(staff.StaffId("589d5100-ff94-52e9-a854-d37bc466fdd3"), "unit", "trunk", staff.ReportsTo(other.id), current_session=staff.StaffId("589d5100-ff94-52e9-a854-d37bc466fdd3"), unit_type=staff.UnitDetails("direct"))
        rows = (OWNER, UNIT, WORKER)
        for members in (rows, (*rows, other, duplicate)):
            _ = self.write_staff(*members)
            reader = session_labels.StaffLabels(staff.StaffSnapshot(members))
            for identity, name in (("", "trunk"), ("", "trunk-unit"), ("", "trunk_unit"),
                                   ("", "show"), ("", "missing"), ("", "bad name"),
                                   (UNIT.id, "show"), (OWNER.id, "trunk"), (WORKER.id, "trunk"),
                                   ("s99999999999", "trunk")):
                with self.subTest(identity=identity, name=name, duplicate=len(members) == 5):
                    environment = {"STAFF_ID": identity} if identity else {}
                    resolved = reader.environment(environment, identity)
                    row = reader.record.by_id(staff.StaffId(resolved.get("CLAUDE_CODE_SESSION_ID", "")))
                    self.showrunner_record(os.getpid(), name, session_id="own-id")
                    role = ANSI.sub("", self.command_lines({"session_id": identity}, **environment)[0]).split(" | ")[0]
                    if row is None:
                        self.assertEqual(role, "unassigned")
                    elif row.kind == "worker":
                        self.assertEqual(role, "worker")
                    elif row.kind == "showrunner":
                        self.assertEqual(role, f"{row.name} showrunner")
                    else:
                        parent = reader.record.by_id(row.parent.id) if isinstance(row.parent, staff.ReportsTo) else None
                        self.assertIsNotNone(parent)
                        assert parent is not None
                        self.assertEqual(role, f"trunk unit for {parent.name}")

    def test_python_and_jq_share_timer_folder_and_name_precedence(self) -> None:
        machine = remote.local_machine()
        doc = self.home / "runner's production.md"
        runner = replace(OWNER, name="hana", doc=staff.LiveDoc(machine, doc))
        folder = str(self.home / "geometry material")
        Path(folder).mkdir()
        _ = (Path(folder) / ".unit.toml").write_text('plan = "docs/plans/material.md"\nresponsibilities = []\n')
        unit = replace(UNIT, name="geometry-material", worktree=staff.PresentWorktree(machine, Path(folder)))
        other = staff.StaffRow(staff.StaffId("589d5100-ff94-52e9-a854-d37bc466fdd3"), "showrunner", "other", staff.StaffRoot(), current_session=staff.StaffId("589d5100-ff94-52e9-a854-d37bc466fdd3"))
        duplicate = replace(unit, id=staff.StaffId("9ac86c12-2241-576a-ba84-431dc42bb778"), parent=staff.ReportsTo(other.id))
        instance = self.home / f".local/state/notifier/showrunner-{runner.id}"
        instance.mkdir(parents=True)
        _ = doc.write_text("# Production\n")
        _ = (instance / "conf").write_text(
            f"TARGET=session:{runner.id}\nCHECK=zsh /scripts/production_check.sh {runner.id}\n")
        cases: list[tuple[str, tuple[staff.StaffRow, ...], dict[str, str], str, str, str, str]] = [
            ("folder gives no identity", (runner, unit, other), {}, "own-id", "other", folder, ""),
            ("timer gives no identity", (runner, unit, other), {}, "runner-id", "other", folder, ""),
            ("native unit before folder and name", (runner, unit, other), {}, unit.id, "other", "/elsewhere", unit.id),
            ("native worker ignores inherited identity", (runner, unit, other, WORKER), {"STAFF_ID": runner.id}, WORKER.id, "hana", folder, WORKER.id),
            ("runtime before timer", (runner, unit, other), {"STAFF_ID": other.id}, runner.id, "", folder, runner.id),
            ("unknown identity", (runner, unit, other), {"STAFF_ID": "s99999999999"}, "runner-id", "hana", folder, ""),
            ("duplicate folders", (runner, unit, other, duplicate), {}, "own-id", "organon", folder, ""),
            ("duplicate falls to name", (runner, unit, other, duplicate), {}, "own-id", "other", folder, ""),
            ("remote folder ignored", (runner, replace(unit, worktree=staff.PresentWorktree("elsewhere", Path(folder))), other),
             {}, "own-id", "other", folder, ""),
            ("removed folder ignored", (runner, replace(unit, worktree=staff.RemovedWorktree(machine, Path(folder))), other),
             {}, "own-id", "organon", folder, ""),
            ("unfilled folder ignored", (runner, replace(unit, worktree=staff.WorktreeUnfilled()), other),
             {}, "own-id", "organon", folder, ""),
            ("descendant is not equal", (runner, unit, other), {}, "own-id", "organon", folder + "/child", ""),
            ("prefix is not equal", (runner, unit, other), {}, "own-id", "organon", folder + "-other", ""),
            ("empty cwd", (runner, unit, other), {}, "own-id", "organon", "", ""),
            ("name fallback", (runner, unit, other), {}, "own-id", "geometry-material_unit", "/elsewhere", ""),
            ("retained name fallback", (runner, unit, other), {"SHOWRUNNER_UNIT_ID": "geometry-material-unit"},
             "own-id", "organon", "/elsewhere", ""),
        ]
        for label, rows, environment, session_id, name, cwd, expected in cases:
            with self.subTest(case=label):
                path = self.write_staff(*rows)
                # Exercise the schema emitted by staff's current writer.
                _ = path.write_text(json.dumps({"schema": 2, "rows": [row.to_json() for row in rows]}))
                reader = session_labels.StaffLabels(staff.StaffSnapshot(rows))
                resolved = reader.environment(environment, session_id)
                row = reader.record.by_id(staff.StaffId(resolved.get("CLAUDE_CODE_SESSION_ID", "")))
                self.assertEqual(row.id if row is not None else "", expected)
                self.showrunner_record(os.getpid(), name, session_id=session_id)
                role = ("worker" if row is not None and row.kind == "worker"
                        else "geometry-material unit for hana" if row is not None and row.kind == "unit"
                        else f"{row.name} showrunner" if row is not None else "unassigned")
                for shell in SHELLS:
                    if shell == "zsh" and label not in ("folder gives no identity", "native worker ignores inherited identity"):
                        continue
                    rendered = self.command_lines({"session_id": session_id, "cwd": cwd}, shell=shell, **environment)
                    self.assertEqual(ANSI.sub("", rendered[0]).split(" | ")[0], role)

    @unittest.skipUnless(shutil.which("zsh"), "zsh is not installed")
    def test_zsh_settings_command_renders_both_lines_without_any_notifier_directory(self) -> None:
        self.assertFalse((self.home / ".local/state/notifier").exists())
        payload = {**limits({"used_percentage": 38}, {"used_percentage": 60}),
                   "workspace": {"current_dir": "/tmp/project"},
                   "model": {"display_name": "Opus"}}

        lines = self.command_lines(payload, shell="zsh")

        self.assertEqual(lines, [
            "unassigned | /tmp/project",
            "Opus | weekly \x1b[92m40% left\x1b[0m",
            "For you: Unavailable",
        ])
        self.assertFalse((self.home / ".local/state/notifier").exists())

    def test_settings_command_finds_fixture_colors_relative_to_the_script_folder(self) -> None:
        config = self.home / "account"
        config.mkdir()
        _ = (config / "account-label").write_text("claude4\n", encoding="utf-8")
        folder = self.home / "project"
        (folder / ".git").mkdir(parents=True)
        _ = (folder / ".git/HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        payload = {**limits({"used_percentage": 95}, {"used_percentage": 89}),
                   "workspace": {"current_dir": str(folder)},
                   "model": {"display_name": "Opus"},
                   "context_window": ContextWindow(total_input_tokens=90_000, context_window_size=100_000)}
        _ = self.write_staff(OWNER, UNIT)
        self.assertEqual(self.command_lines({**payload, "session_id": UNIT.id}, CLAUDE_CONFIG_DIR=str(config)), [
            "\x1b[33mtrunk unit for show\x1b[0m | ~/project | main",
            "\x1b[38;2;255;135;0mclaude4\x1b[0m | Opus | \x1b[91m90,000\x1b[0m | 5-hour \x1b[91m5% left\x1b[0m | weekly \x1b[92m11% left\x1b[0m",
        ])

    def test_settings_command_with_a_missing_config_keeps_plain_text(self) -> None:
        scripts = self.home / "scripts/statusline"
        scripts.mkdir(parents=True)
        for name in ("statusline.sh", "statusline.jq", "assignment.py"):
            _ = (scripts / name).write_text((PROGRAM.parent / name).read_text(encoding="utf-8"), encoding="utf-8")
        copy_runtime(self.home, configuration=False)
        command = CONSOLE_HOST_SHELL + f'statusline="{scripts}"; . "$statusline/statusline.sh"'
        payload = {**limits({"used_percentage": 95}, {"used_percentage": 90}),
                   "context_window": ContextWindow(total_input_tokens=90_000, context_window_size=100_000)}
        _ = self.write_staff(OWNER, UNIT, WORKER)
        self.assertEqual(self.command_lines({**payload, "session_id": WORKER.id}, command=command), [
            "worker | ~",
            "90,000 | 5-hour 5% left | weekly 10% left",
            "For you: Unavailable",
        ])

    def test_a_session_with_no_mark_is_unassigned(self) -> None:
        self.assertEqual(self.role(), "unassigned")

    def test_notifier_timers_and_inherited_environment_do_not_assign_a_session(self) -> None:
        self.timer(f"showrunner-{OWNER.id}", f"session:{OWNER.id}")
        self.assertEqual(self.role(SHOWRUNNER_UNIT="show", UNIT_TEAM_ROLE="impl"), "unassigned")

    def test_the_account_label_follows_the_role(self) -> None:
        config = self.home / "config"
        config.mkdir()
        _ = (config / "account-label").write_text("claude4\n", encoding="utf-8")
        lines = [ANSI.sub("", line) for line in self.command_lines({"session_id": "aaaa-1111"},
                                                                    CLAUDE_CONFIG_DIR=str(config))]
        self.assertEqual(lines[0].split(" | ")[0], "unassigned")
        self.assertEqual(lines[1], "claude4")


if __name__ == "__main__":
    _ = unittest.main()
