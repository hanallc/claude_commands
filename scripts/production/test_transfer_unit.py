"""Change the staff parent without publishing work."""
from __future__ import annotations

import unittest
import json
import os
import subprocess
from contextlib import AbstractContextManager
from dataclasses import replace
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.lib import models_registry, registry_rows
from scripts.message import send
from scripts.production import staff, staff_move, unit_config
from scripts.production import stall_watch
from scripts.production.production_names import LIVE_DOCUMENT_SUFFIX, MERGE_CHECKOUT_FIELD
from scripts.production.staff_test_support import fixture_member, unit_membership
from scripts.production.transfer_unit_test_support import UnitTransferFixture


class UnitTransferTests(UnitTransferFixture):
    def test_transfer_keeps_the_staff_folder_when_the_director_runs_elsewhere(self) -> None:
        director = self.root / "director-folder"
        director.mkdir()
        row = unit_membership("demo", "alpha")
        _ = staff.set_worktree(row.id, staff.PresentWorktree("natedev", director), expected=row.worktree)
        self.assert_ok(self.transfer("apply"))
        retained = unit_membership("other", "alpha")
        self.assertEqual(retained.id, row.id)
        self.assertEqual(retained.worktree, staff.PresentWorktree("natedev", director))
        self.assertTrue(self.unit.is_dir())

    @override
    def setUp(self) -> None:
        super().setUp()
        for production_name, checkout in (("demo", self.giving), ("other", self.receiving)):
            owner = next(row for row in staff.find(kind="showrunner") if row.name == production_name)
            _ = staff.set_doc(owner.id, staff.LiveDoc("natedev", checkout / f"docs/plans/{production_name}-production.md"))

    def test_transfer_changes_only_parent_and_preserves_locations_and_config_bytes(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        row = staff.set_worktree(row.id, staff.PresentWorktree("natedev", self.unit), expected=row.worktree)
        receiving = next(row for row in staff.find(kind="showrunner") if row.name == "other")
        assert isinstance(row.parent, staff.ReportsTo)
        giving = staff.by_id(row.parent.id)
        assert giving is not None
        parents = tuple(staff.set_doc(parent.id, staff.LiveDoc(
            "natedev", checkout / "docs/plans" / f"{parent.name}-production.md"))
            for parent, checkout in ((giving, self.giving), (receiving, self.receiving)))
        _ = unit_config.write(self.unit, unit_config.UnitConfig(
            unit_config.PlanFile(Path("docs/plans/alpha.md")), unit_config.AppPort(8123), ("review",)))
        path = self.unit / ".unit.toml"
        before = path.read_bytes(), path.stat().st_mtime_ns
        with self.subTest(destination="enrolled without a serving merge unit"):
            _ = self.git("switch", "-c", "main")
            live = self.giving / "docs/plans" / f"other-production{LIVE_DOCUMENT_SUFFIX}"
            self.write(live, self.production_doc("other", self.receiving)
                       + f"- **{MERGE_CHECKOUT_FIELD}:** `{self.receiving}`\n")
            _ = staff.set_doc(receiving.id, staff.LiveDoc("natedev", live))
            refused = self.transfer("apply")
            self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
            self.assertIn("add a merge unit before adding other units", refused.stderr)
            self.assertEqual(staff.by_id(row.id), row)
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
            assert isinstance(parents[1].doc, staff.LiveDoc)
            _ = staff.set_doc(receiving.id, parents[1].doc)
            _ = self.git("switch", "demo")
        self.assert_ok(self.transfer("apply"))
        self.assertEqual(staff.by_id(row.id), replace(row, parent=staff.ReportsTo(receiving.id)))
        self.assertEqual(tuple(staff.by_id(parent.id) for parent in parents), parents)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertTrue(self.unit.is_dir())
        self.assertEqual(self.git("check-ignore", ".unit.toml", cwd=self.unit), ".unit.toml")
        self.assert_ok(self.transfer("apply"))
        self.assertEqual(staff.by_id(row.id), replace(row, parent=staff.ReportsTo(receiving.id)))
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_transfer_preserves_staff_keyed_stall_files(self) -> None:
        row = unit_membership("demo", "alpha")
        directory = self.root / "state/stall-watch"
        directory.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(stall_watch, "STATE_DIR", directory):
            watch = stall_watch.watched_staff_unit("demo", "alpha", row)
            stretch, prompt = watch.stretch_path, watch.prompt_path
            _ = stretch.write_text('{"since": 17}\n')
            _ = prompt.write_text('{"key": "stall-watch:prompt:' + row.id + '"}\n')
            before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in (stretch, prompt)}
            self.assert_ok(self.transfer("apply"))
            moved = unit_membership("other", "alpha")
            watch = stall_watch.watched_staff_unit("other", "alpha", moved)
            self.assertEqual(watch.stretch_path, stretch)
            self.assertEqual(watch.prompt_path, prompt)
            self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in before}, before)

    def test_plan_then_apply_finishes_source_updates_after_a_staff_move(self) -> None:
        row = unit_membership("demo", "alpha")
        parent = next(row for row in staff.find(kind="showrunner") if row.name == "other")
        _ = staff_move.move_unit("demo", "alpha", "other")
        before = self.staff_file.read_bytes()
        planned = self.transfer("plan")
        self.assert_ok(planned)
        self.assertEqual(self.staff_file.read_bytes(), before)
        self.assert_ok(self.transfer("apply"))
        self.assertEqual(staff.snapshot().by_id(row.id), staff.StaffRow(row.id, "unit", row.name, staff.ReportsTo(parent.id), current_session=row.id,
                                worktree=staff.PresentWorktree("natedev", self.unit), doc=staff.DocUnfilled(), home=row.home, unit_type=staff.UnitDetails("direct")))
        self.assert_ok(self.transfer("verify"))

    def test_transfer_changes_only_the_staff_parent(self) -> None:
        row = unit_membership("demo", "alpha")
        parent = next(item for item in staff.find(kind="showrunner") if item.name == "other")
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        with mock.patch.object(staff_move, "move_unit", wraps=staff_move.move_unit) as move_tab:
            result = self.transfer("apply")
            self.assert_ok(result)
        move_tab.assert_called_once_with("demo", "alpha", "other",
                                         identity=staff_move.PinnedUnit(row.id, parent.id))
        self.assertEqual(staff.by_id(row.id), replace(row, parent=staff.ReportsTo(parent.id)))
        changed = {path for path in before if path.read_bytes() != before[path]}
        self.assertEqual(changed, {self.staff_file})
        expected = [["--to", str(row.id), "--from", "showrunners", "--key",
                     f"transfer:{row.id}:{parent.id}", "--text", "Your unit now belongs to production other."]]
        self.assertEqual(self.messages(), expected)
        self.assertIn("told alpha", result.stdout)
        self.assertFalse(any("shutdown.py" in word or "launch_agent" in word
                             for command in self.commands for word in command))
        settled = {path: path.read_bytes() for path in before}
        self.assert_ok(self.transfer("apply"))
        self.assertEqual({path: path.read_bytes() for path in before}, settled)
        self.assertEqual(self.messages(), expected)

    def test_transfer_recovers_the_profile_before_notice_or_placement(self) -> None:
        prefix = f"i1716-{self.root.parent.name}-2"
        models = self.root / "profiles.conf"
        self.env.update(MODELS_CONFIG_FILE=str(models), MODELS_CONFIG_TIER_ONLY="1")
        _ = self.enterContext(cast(AbstractContextManager[object],
                                  mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(models)})))
        source = Path(__file__).resolve().parents[2]
        defaults = (source / "config/models.conf").read_text()
        for stop_at in ("registry", "staff", "collision", "inherited", "peer"):
            with self.subTest(stop_at=stop_at):
                giving, receiving, foreign = (f"{prefix}-{stop_at}-{side}" for side in ("east", "west", "north"))
                name = f"{prefix}-{stop_at}-comet"
                east_doc = self.giving / f"{giving}.md"
                west_doc = self.receiving / f"{receiving}.md"
                self.write(east_doc, self.production_doc("demo", self.giving))
                self.write(west_doc, self.production_doc("other", self.receiving))
                east = fixture_member("showrunner", name=giving, doc=staff.LiveDoc("natedev", east_doc))
                west = fixture_member("showrunner", name=receiving, doc=staff.LiveDoc("natedev", west_doc))
                north = fixture_member("showrunner", name=foreign)
                row = fixture_member("unit", name=name, parent=east.id,
                                     worktree=staff.PresentWorktree("natedev", self.root / name))
                neighbor = fixture_member("unit", name=name, parent=north.id)
                old, new, other = (f"unit.{parent}/{name}" for parent in (giving, receiving, foreign))
                fallback, value, neighbor_value = "claude:opus:high", "claude:sonnet:medium", "claude:opus:low"
                saved = f"{defaults}\n[roles]\nunit={fallback}\n{other}={neighbor_value}\n"
                if stop_at != "inherited":
                    saved += f"{old}={value}\n"
                if stop_at == "collision":
                    saved += f"{new}={value}\n"
                self.write(models, saved)
                notice_count = len(self.messages())
                args = [giving, name, receiving]
                if stop_at == "collision":
                    result = self.invoke(["apply", *args])
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(row.id, result.stderr)
                    self.assertEqual(staff.by_id(row.id), row)
                    self.assertEqual(models.read_text(), saved)
                    self.assertEqual(len(self.messages()), notice_count)
                    continue
                if stop_at in ("registry", "staff"):
                    stage = staff.ProfileOperationStage.PUBLISHED if stop_at == "registry" else staff.ProfileOperationStage.COMPLETE
                    publish_stage = staff.record_profile_stage

                    def interrupt(operation: str, next_stage: staff.ProfileOperationStage, revision: str = "") -> None:
                        if next_stage == stage:
                            raise OSError(f"interrupt after {stop_at}")
                        publish_stage(operation, next_stage, revision)

                    with mock.patch.object(staff, "record_profile_stage", side_effect=interrupt):
                        failed = self.invoke(["apply", *args])
                    self.assertNotEqual(failed.returncode, 0)
                    self.assertIn(f"interrupt after {stop_at}", failed.stderr)
                    with self.assertRaisesRegex(models_registry.ProfileChangePending, str(row.id)):
                        _ = models_registry.resolve_profile_owner("unit", row.id, staff.snapshot())
                    self.assertNotIn(("roles", old), registry_rows.values(models.read_text()))
                    self.assertEqual(len(self.messages()), notice_count)
                if stop_at == "peer":
                    with self.machine("mac"):
                        moved = staff.move(row.id, staff.ReportsTo(west.id))
                    self.assertEqual(moved, replace(row, parent=staff.ReportsTo(west.id)))
                    self.assertEqual(len(self.messages()), notice_count)
                recovery = "verify" if stop_at == "staff" else "apply"
                self.assert_ok(self.invoke([recovery, *args]))
                self.assert_ok(self.invoke(["verify", *args]))
                self.assertEqual(staff.by_id(row.id), replace(row, parent=staff.ReportsTo(west.id)))
                self.assertEqual(staff.by_id(neighbor.id), neighbor)
                current = registry_rows.values(models.read_text())
                self.assertNotIn(("roles", old), current)
                self.assertEqual(current.get(("roles", new)), None if stop_at == "inherited" else value)
                self.assertEqual(current[("roles", other)], neighbor_value)
                notices = self.messages()[notice_count:]
                self.assertEqual(len(notices), 1)
                self.assertEqual(notices[0][notices[0].index("--key") + 1], f"transfer:{row.id}:{west.id}")
                result = subprocess.run(
                    [str(source / "scripts/lib/py"), "-c",
                     "import json, sys; from scripts.lib import models_registry as m; from scripts.production import staff; "
                     + "owner = m.resolve_profile_owner('unit', sys.argv[1], staff.snapshot()); "
                     + "profile = m.resolve_owned_profile(owner, m.launch_snapshot()); "
                     + "print(json.dumps([profile.key, profile.triple.value()]))", row.id],
                    cwd=source, env=self.env, capture_output=True, text=True, check=True, timeout=15)
                self.assertEqual(json.loads(result.stdout), ["unit", fallback] if stop_at == "inherited" else [new, value])
        before = models.read_bytes()
        self.assert_ok(self.transfer("apply"))
        self.assertEqual(models.read_bytes(), before)

    def test_tab_move_failure_keeps_one_notice_after_the_parent_changes(self) -> None:
        row = unit_membership("demo", "alpha")
        parent = next(item for item in staff.find(kind="showrunner") if item.name == "other")
        with mock.patch.object(staff_move, "move_unit", side_effect=OSError("tab move failed")):
            result = self.transfer("apply")
        self.assertEqual(result.returncode, 1)
        self.assertIn("tab move failed", result.stderr)
        self.assertEqual(staff.by_id(row.id), replace(row, parent=staff.ReportsTo(parent.id)))
        expected = [["--to", str(row.id), "--from", "showrunners", "--key",
                     f"transfer:{row.id}:{parent.id}", "--text", "Your unit now belongs to production other."]]
        self.assertEqual(self.messages(), expected)
        self.assertIn("told alpha", result.stdout)
        self.assert_ok(self.transfer("apply"))
        self.assertEqual(self.messages(), expected)

    def test_transfer_notice_address_resolves_to_the_moved_staff_row(self) -> None:
        row = unit_membership("demo", "alpha")
        parent = next(item for item in staff.find(kind="showrunner") if item.name == "other")
        self.assert_ok(self.transfer("apply"))
        message = self.messages()[0]
        target = message[message.index("--to") + 1]
        self.assertEqual(target, str(row.id))
        self.assertEqual(send.resolve_staff_recipient(target, staff.snapshot()),
                         replace(row, parent=staff.ReportsTo(parent.id)))

    def test_transfer_preserves_branch_tips_and_plan_bytes(self) -> None:
        plan = self.unit / "docs/plans/alpha.md"
        before = plan.read_bytes()
        tips = self.git("rev-parse", "demo", "other", "demo-alpha", "origin/demo-alpha")
        self.assert_ok(self.transfer("apply"))
        self.assertEqual(self.git("rev-parse", "demo", "other", "demo-alpha", "origin/demo-alpha"), tips)
        self.assertEqual(plan.read_bytes(), before)
        self.assertTrue(self.unit.is_dir())
        self.assert_ok(self.transfer("verify"))


if __name__ == "__main__":
    _ = unittest.main()
