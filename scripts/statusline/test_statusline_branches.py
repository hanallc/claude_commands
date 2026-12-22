"""Check cached branches and staff labels in the status line."""

from __future__ import annotations
from scripts.lint.memory_test_support import write_config_fixture
import os
import shutil
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import final
from scripts.production import staff
from scripts.agents import remote
from scripts.statusline import assignment
from scripts.statusline.statusline_test_support import (
    limits,
    ANSI, OWNER, PRODUCER, RoleFixture, SHELLS, UNIT, WORKER, fixture_colors,
)


@final
class RoleTests(RoleFixture):
    def test_the_branch_goes_when_a_nearer_git_link_appears(self) -> None:
        parent = self.home / "parent"
        folder = parent / "project"
        folder.mkdir(parents=True)
        render = self.cache_shell(folder)
        self.assertIn("cached-branch", render(UNIT.id, "/bin/sh"))
        (parent / ".git").symlink_to("missing")
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.assertNotIn("cached-branch", render(UNIT.id, shell))

    def test_a_session_id_with_a_newline_is_unassigned(self) -> None:
        render = self.cache_shell()
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.assertEqual(ANSI.sub("", render(UNIT.id + "\n", shell)).splitlines()[0], "unassigned | ~")

    def test_reset_times_take_the_zone_from_the_setting_and_its_label(self) -> None:
        reset = int(datetime(2026, 12, 3, 12, tzinfo=timezone.utc).timestamp())
        payload = limits({"used_percentage": 95, "resets_at": reset}, {"used_percentage": 60})
        configuration = self.home / "override-config"
        _ = write_config_fixture(configuration / "user_zone.conf", "zone=America/Curacao\n")
        _ = fixture_colors(configuration / "statusline.conf")
        reads = self.home / "config-reads"
        for shell in (*SHELLS, shutil.which("dash")):
            with self.subTest(shell=shell or "dash unavailable"):
                if shell is None:
                    self.skipTest("dash is not on PATH")
                _ = reads.write_text("")
                line = self.command_lines(payload, shell=shell, CONF_DIR=str(configuration), CONF_READ_LOG=str(reads))[1]
                self.assertIn("5-hour \x1b[91m5% left\x1b[0m until 08:00 AST", line)
                self.assertIn("statusline", reads.read_text().splitlines())
                self.assertIn("user_zone", reads.read_text().splitlines())
                pinned = self.command_lines(payload, shell=shell, CONF_DIR=str(configuration),
                                            USER_ZONE="Europe/Paris")[1]
                self.assertIn("until 13:00 CET", pinned)

    def test_the_unit_label_is_its_staff_name_and_never_its_plan(self) -> None:
        runner = replace(OWNER, name="production", current_session=staff.StaffId("0c373d45-68b5-4292-85bb-2223c0ffe5b5"))
        unit = replace(UNIT, current_session=staff.StaffId("59a78f32-fccb-4988-ae0a-a740b45a9859"),
                       worktree=staff.PresentWorktree(remote.local_machine(), self.home))
        _ = (self.home / ".unit.toml").write_text('plan = "docs/plans/roles.md"\nresponsibilities = []\n')
        (self.home / ".git").mkdir()
        _ = (self.home / ".git/HEAD").write_text("ref: refs/heads/feature/roles\n", encoding="utf-8")
        _ = self.write_staff(runner, unit)
        self.assertEqual(assignment.assignment(staff.StaffSnapshot((runner, unit)), runner.current_session),
                         ("production showrunner", "showrunner"))
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.assertEqual(self.first_line(runner.current_session, shell=shell), "production showrunner | ~")
                self.assertEqual(self.first_line(unit.current_session, shell=shell),
                                 "trunk unit for production | ~ | feature/roles")

    def test_status_line_names_each_test_kind(self) -> None:
        runner = replace(OWNER, kind="test_showrunner")
        unit = replace(UNIT, kind="test_unit")
        worker = replace(WORKER, kind="test_worker")
        producer = replace(PRODUCER, kind="test_producer")
        _ = self.write_staff(runner, unit, worker, producer)
        for row in (runner, unit, worker, producer):
            with self.subTest(kind=row.kind):
                self.assertEqual(self.first_line(row.current_session), f"{row.name} {row.kind} | ~")

    def test_unit_branch_follows_the_repository_files(self) -> None:
        _ = self.write_staff(OWNER, UNIT)
        cases = (
            ("checkout", "checkout", "ref: refs/heads/feature/status-line\n", "", "feature/status-line"),
            ("relative worktree", "relative", "ref: refs/heads/worktree-relative\n", "", "worktree-relative"),
            ("absolute worktree", "absolute", "ref: refs/heads/worktree-absolute\n", "", "worktree-absolute"),
            ("subfolder", "checkout", "ref: refs/heads/main\n", "src/nested", "main"),
            ("symbolic link", "symlink", "ref: refs/heads/linked-folder\n", "src/nested", "linked-folder"),
            ("detached", "checkout", "0123456789abcdef0123456789abcdef01234567\n", "", "detached 0123456"),
            ("no repository", "none", "", "", ""),
            ("missing HEAD", "missing", "", "", ""),
            ("unreadable HEAD", "unreadable", "", "", ""),
            ("missing gitdir", "relative", "", "", ""),
        )
        for name, layout, head, subfolder, branch in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory(dir=self.home) as directory:
                folder = Path(directory) / "project"
                folder.mkdir()
                gitdir = folder / ".git"
                if layout in ("relative", "absolute"):
                    gitdir = Path(directory) / "metadata"
                    target = "../metadata" if layout == "relative" else str(gitdir)
                    _ = (folder / ".git").write_text(f"gitdir: {target}\n", encoding="utf-8")
                if layout != "none" and not (layout == "relative" and not head):
                    gitdir.mkdir()
                    if head:
                        _ = (gitdir / "HEAD").write_text(head, encoding="utf-8")
                    elif layout == "unreadable":
                        (gitdir / "HEAD").mkdir()
                current = folder / subfolder
                current.mkdir(parents=True, exist_ok=True)
                if layout == "symlink":
                    link = Path(directory) / "session"
                    link.symlink_to(current, target_is_directory=True)
                    current = link
                path = "~/" + str(current.relative_to(self.home))
                expected = f"trunk unit for show | {path}" + (f" | {branch}" if branch else "")
                for shell in SHELLS:
                    with self.subTest(shell=shell):
                        line = self.command_lines({"session_id": UNIT.id, "workspace": {"current_dir": str(current)}}, shell=shell)[0]
                        self.assertEqual(ANSI.sub("", line), expected)

    def test_unit_branch_uses_the_displayed_folder(self) -> None:
        _ = self.write_staff(OWNER, UNIT)
        (self.home / ".git").mkdir()
        _ = (self.home / ".git/HEAD").write_text("ref: refs/heads/process-folder\n", encoding="utf-8")
        for name in ("workspace", "cwd"):
            folder = self.home / name
            (folder / ".git").mkdir(parents=True)
            _ = (folder / ".git/HEAD").write_text(f"ref: refs/heads/{name}-folder\n", encoding="utf-8")
        cases: tuple[tuple[dict[str, object], str, str], ...] = (
            ({"workspace": {"current_dir": str(self.home / "workspace")}, "cwd": str(self.home / "cwd")}, "~/workspace", "workspace-folder"),
            ({"cwd": str(self.home / "cwd")}, "~/cwd", "cwd-folder"),
            ({}, "~", "process-folder"),
            ({"workspace": {"current_dir": ""}, "cwd": str(self.home / "cwd")}, "~", "process-folder"),
        )
        for payload, path, branch in cases:
            for shell in SHELLS:
                with self.subTest(payload=payload, shell=shell):
                    line = self.command_lines({**payload, "session_id": UNIT.id}, shell=shell)[0]
                    self.assertEqual(ANSI.sub("", line), f"trunk unit for show | {path} | {branch}")

    def test_other_roles_omit_the_repository_branch(self) -> None:
        _ = self.write_staff(OWNER, UNIT, WORKER, PRODUCER)
        (self.home / ".git").mkdir()
        _ = (self.home / ".git/HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        for session_id, label in ((OWNER.id, "show showrunner"), (WORKER.id, "worker"),
                                  (PRODUCER.current_session, "morty the producer"), ("unknown", "unassigned")):
            for shell in SHELLS:
                with self.subTest(session_id=session_id, shell=shell):
                    self.assertEqual(self.first_line(session_id, shell=shell), f"{label} | ~")

    def test_staff_assignment_survives_a_restart_without_any_environment_labels(self) -> None:
        _ = self.write_staff(OWNER, UNIT)
        self.showrunner_record(os.getpid(), "trunk", session_id="own-id")
        for shell in SHELLS:
            with self.subTest(shell=shell):
                line = self.command_lines({"session_id": UNIT.id}, shell=shell)[0]
                self.assertEqual(line.split(" | ")[0], "\x1b[33mtrunk unit for show\x1b[0m")
                self.assertEqual(self.command_lines({"session_id": "other-id"}, shell=shell)[0].split(" | ")[0],
                                 "unassigned")

    def test_current_staff_parent_and_name_are_read_each_refresh(self) -> None:
        for name in ("initial", "renamed"):
            _ = self.write_staff(staff.StaffRow(OWNER.id, "showrunner", name, staff.StaffRoot(), current_session=OWNER.id), UNIT)
            for shell in SHELLS:
                with self.subTest(name=name, shell=shell):
                    self.assertEqual(ANSI.sub("", self.command_lines({"session_id": UNIT.id}, shell=shell)[0]),
                                     f"trunk unit for {name} | ~")

    def test_staff_identity_wins_over_stale_environment_and_the_registry_name(self) -> None:
        _ = self.write_staff(OWNER, UNIT, WORKER)
        self.showrunner_record(os.getpid(), "show", session_id="own-id")
        for shell in SHELLS:
            with self.subTest(shell=shell):
                line = self.command_lines({"session_id": WORKER.id}, shell=shell, STAFF_ID=OWNER.id,
                                          SHOWRUNNER_UNIT="wrong", UNIT_TEAM_ROLE="director")[0]
                self.assertEqual(ANSI.sub("", line), "worker | ~")
                self.assertEqual(self.command_lines({"session_id": OWNER.id}, shell=shell, STAFF_ID=WORKER.id,
                                                    SHOWRUNNER_UNIT="wrong")[0].split(" | ")[0],
                                 "\x1b[38;5;141mshow showrunner\x1b[0m")

    def test_unknown_staff_identity_never_adopts_a_same_named_row(self) -> None:
        _ = self.write_staff(OWNER, UNIT)
        self.showrunner_record(os.getpid(), "trunk", session_id="own-id")
        self.assertTrue(self.command_lines({"session_id": "own-id"}, STAFF_ID="s99999999999")[0]
                        .startswith("unassigned | "))


if __name__ == "__main__":
    _ = unittest.main()
