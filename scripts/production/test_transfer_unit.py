"""Change the staff parent without publishing work."""
from __future__ import annotations

import unittest
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import cast, override
from unittest import mock
from uuid import uuid4

from scripts.lib import conf_fixture, models_registry, registry_rows
from scripts.lib.test_models_registry import unchanged_profile
from scripts.message import send
from scripts.production import staff, staff_move, transfer_unit, unit_config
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
        models = self.root / "profiles.conf"
        self.write(models, conf_fixture.TEST_CONFIG_DEFAULTS["models.conf"])
        with (mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(models)}),
              unchanged_profile(self, models, rename=True)):
            row = staff.rename(row.id, "i1716-prefixed-alpha")
        args = ["apply", "demo", row.name, "other"]
        parent = next(item for item in staff.find(kind="showrunner") if item.name == "other")
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        with mock.patch.object(staff_move, "move_unit", wraps=staff_move.move_unit) as move_tab:
            result = self.invoke(args)
            self.assert_ok(result)
        move_tab.assert_called_once_with("demo", row.name, "other",
                                         identity=staff_move.PinnedUnit(row.id, parent.id))
        self.assertEqual(staff.by_id(row.id), replace(row, parent=staff.ReportsTo(parent.id)))
        changed = {path for path in before if path.read_bytes() != before[path]}
        self.assertEqual(changed, {self.staff_file})
        expected = [["--to", str(row.id), "--from", "showrunners", "--key",
                     f"transfer:{row.id}:{parent.id}", "--text", "Your unit now belongs to production other."]]
        self.assertEqual(self.messages(), expected)
        self.assertIn(f"told {row.name}", result.stdout)
        self.assertFalse(any("shutdown.py" in word or "launch_agent" in word
                             for command in self.commands for word in command))
        settled = {path: path.read_bytes() for path in before}
        self.assert_ok(self.invoke(args))
        self.assertEqual({path: path.read_bytes() for path in before}, settled)
        self.assertEqual(self.messages(), expected)

    def test_transfer_recovers_the_profile_before_notice_or_placement(self) -> None:
        prefix = f"i1716-{self.root.parent.name}-2"
        models = self.root / "profiles.conf"
        self.env.update(MODELS_CONFIG_FILE=str(models), MODELS_CONFIG_TIER_ONLY="1")
        _ = self.enterContext(cast(AbstractContextManager[object],
                                  mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(models)})))
        source = Path(__file__).resolve().parents[2]
        defaults = conf_fixture.TEST_CONFIG_DEFAULTS["models.conf"]
        for stop_at in ("cross", "live unit", "test unit", "live staff", "registry", "staff", "staff id", "notice", "failed notice", "collision",
                        "operator edit", "inherited", "peer", "mixed"):
            with self.subTest(stop_at=stop_at):
                label = stop_at.replace(" ", "-")
                case_prefix = f"fixture-{label}" if stop_at in ("staff", "mixed", "live staff", "cross", "live unit", "test unit") else f"{prefix}-{label}"
                giving, receiving, foreign = (f"{case_prefix}-{side}" for side in ("east", "west", "north"))
                name = f"{case_prefix}-comet"
                east_doc = self.giving / f"{giving}.md"
                west_doc = self.receiving / f"{receiving}.md"
                self.write(east_doc, self.production_doc("demo", self.giving))
                self.write(west_doc, self.production_doc("other", self.receiving))
                parent_kind = "showrunner" if stop_at in ("mixed", "live staff", "test unit") else "test_showrunner"
                east = fixture_member(parent_kind, name=giving, doc=staff.LiveDoc("natedev", east_doc))
                west = fixture_member("showrunner" if stop_at == "cross" else parent_kind, name=receiving,
                                      doc=staff.LiveDoc("natedev", west_doc))
                north = fixture_member(parent_kind, name=foreign)
                kind = "unit" if stop_at in ("mixed", "live staff") else "test_unit"
                row = fixture_member(kind, name=name, parent=east.id,
                                     worktree=staff.PresentWorktree("natedev", self.root / name))
                neighbor = fixture_member(kind, name=name, parent=north.id)
                old, new, other = (f"unit.{parent}/{name}" for parent in (giving, receiving, foreign))
                fallback, value, neighbor_value = "claude:opus:high", "claude:sonnet:medium", "claude:opus:low"
                saved = f"{defaults}\n[roles]\nunit={fallback}\n{other}={neighbor_value}\n"
                if stop_at not in ("inherited", "mixed"):
                    saved += f"{old}={value}\n"
                if stop_at == "collision":
                    saved += f"{new}={value}\n"
                self.write(models, saved)
                notice_count = len(self.messages())
                args = [giving, row.id if stop_at == "staff id" else name, receiving]
                moved = replace(row, parent=staff.ReportsTo(west.id))
                if stop_at in ("live unit", "test unit"):
                    snapshot = staff.initial_snapshot()
                    opposite = replace(row, kind="unit" if stop_at == "live unit" else "test_unit")
                    mixed = replace(snapshot, rows=tuple(
                        opposite if item.id == row.id else item for item in snapshot.rows))
                    with staff.supplied_snapshot(mixed):
                        for selector in (row.id, row.name):
                            with self.assertRaisesRegex(ValueError, "no unit or destination staff row"):
                                _ = transfer_unit.build(giving, selector, receiving)
                    self.assertEqual(models.read_text(), saved)
                    self.assertEqual(len(self.messages()), notice_count)
                    continue
                if stop_at == "collision":
                    result = self.invoke(["apply", *args])
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(row.id, result.stderr)
                    self.assertEqual(staff.by_id(row.id), row)
                    self.assertEqual(models.read_text(), saved)
                    self.assertEqual(len(self.messages()), notice_count)
                    continue
                if stop_at in ("cross", "mixed"):
                    unreadable = self.staff_file.with_name(self.staff_file.name + "-profiles") / "invalid.json"
                    self.write(unreadable, "invalid receipt")
                    try:
                        if stop_at == "cross":
                            self.assertIsNone(staff.recover_profile_transfer(east.id, name, west.id))
                        with unchanged_profile(self, models, locked_member=row.id):
                            result = self.invoke(["apply", *args])
                            if stop_at == "cross":
                                self.assertNotEqual(result.returncode, 0)
                                self.assertIn("requires a test_showrunner parent", result.stderr)
                                self.assertEqual(staff.by_id(row.id), row)
                                self.assertEqual(len(self.messages()), notice_count)
                                continue
                            self.assert_ok(result)
                            self.assert_ok(self.invoke(["verify", *args]))
                    finally:
                        unreadable.unlink()
                    self.assertEqual(staff.by_id(row.id), replace(row, parent=staff.ReportsTo(west.id)))
                    self.assertEqual(models.read_text(), saved)
                    self.assertEqual(len(self.messages()[notice_count:]), 1)
                    self.assertNotIn("--delivery-id", self.messages()[-1])
                    continue
                if stop_at == "operator edit":
                    publish = models_registry.publish_profile_ownership
                    edited = saved.replace(f"{old}={value}", f"{old}=claude:opus:medium")

                    def edit_before_publication(path: Path, rows: tuple[staff.ProfileRowTransition, ...],
                                                operation: str, members: tuple[str, ...], settled: Callable[[], bool]) -> str:
                        self.write(models, edited)
                        return publish(path, rows, operation, members, settled)

                    with mock.patch.object(models_registry, "publish_profile_ownership", side_effect=edit_before_publication):
                        failed = self.invoke(["apply", *args])
                    self.assertNotEqual(failed.returncode, 0)
                    self.assertIn(row.id, failed.stderr)
                    self.assertEqual(staff.by_id(row.id), row)
                    self.assertEqual(models.read_text(), edited)
                    self.assertEqual(len(self.messages()), notice_count)
                    resolved = models_registry.resolve_profile_owner("unit", row.id, staff.snapshot())
                    self.assertEqual(models_registry.resolve_owned_profile(resolved, models_registry.launch_snapshot()).triple.value(),
                                     "claude:opus:medium")
                    _ = models_registry.save_registry(models, edited, saved, "correct the transferred profile")
                    self.assertEqual(models.read_text(), registry_rows.space_groups(saved))
                if stop_at in ("live staff", "registry", "staff", "staff id"):
                    target = staff.ProfilePublished if stop_at == "registry" else staff.ProfileComplete
                    publish_stage = staff.record_profile_stage

                    def interrupt(operation: str, stage: staff.ProfilePublished | staff.ProfileComplete | staff.ProfileRejected) -> None:
                        if isinstance(stage, target):
                            raise OSError(f"interrupt after {stop_at}")
                        publish_stage(operation, stage)

                    with mock.patch.object(staff, "record_profile_stage", side_effect=interrupt):
                        failed = self.invoke(["apply", *args])
                    self.assertNotEqual(failed.returncode, 0)
                    self.assertIn(f"interrupt after {stop_at}", failed.stderr)
                    if stop_at != "live staff":
                        with self.assertRaisesRegex(models_registry.ProfileChangePending, str(row.id)):
                            _ = models_registry.resolve_profile_owner("unit", row.id, staff.snapshot())
                    self.assertNotIn(("roles", old), registry_rows.values(models.read_text()))
                    self.assertEqual(len(self.messages()), notice_count)
                if stop_at == "staff id":
                    current = staff.by_id(row.id)
                    self.assertEqual(current, moved)
                    assert current is not None
                    stamp = datetime.now(timezone.utc)
                    owned = staff.publish_owner(current, current.current_session, "claude", "natedev", started_at=stamp)
                    session = staff.native_id(str(uuid4()))
                    moved = staff.update_current_session(owned.current_session, session, expected_owner=owned,
                                                         owner_start=staff.NativeOwnerStart("claude", "natedev", stamp))
                    self.assertEqual(moved.current_session, session)
                    self.assertIsInstance(moved.ownership, staff.RecordedOwnership)
                    self.assertNotEqual(moved.ownership, owned.ownership)
                    with self.assertRaisesRegex(models_registry.ProfileChangePending, str(row.id)):
                        _ = models_registry.resolve_profile_owner("unit", row.id, staff.snapshot())
                if stop_at == "peer":
                    with self.machine("mac"):
                        self.assertEqual(staff.move(row.id, staff.ReportsTo(west.id)), moved)
                    self.assertEqual(len(self.messages()), notice_count)
                if stop_at == "failed notice":
                    self.env["TRANSFER_SEND_FAIL_TO"] = row.id
                    try:
                        failed = self.invoke(["apply", *args])
                    finally:
                        del self.env["TRANSFER_SEND_FAIL_TO"]
                    self.assert_ok(failed)
                    self.assertIn(f"could not tell {name}", failed.stdout)
                    self.assertEqual(staff.by_id(row.id), moved)
                    self.assert_ok(self.invoke(["apply", receiving, name, giving]))
                    self.assertEqual(staff.by_id(row.id), row)
                    self.assertEqual(len(self.messages()[notice_count:]), 2)
                    notice_count += 2
                if stop_at == "notice":
                    record_delivery = staff.record_profile_transfer_delivery
                    attempts = self.root / "notice-attempts"
                    transport = self.root / "fake_send.py"
                    newline = repr("\n")
                    save_notice = f"write_text_atomic(path, previous + json.dumps(sys.argv[1:]) + {newline})"
                    self.write(transport, transport.read_text().replace(save_notice, "\n".join((
                        f"with Path({str(attempts)!r}).open('a') as log: log.write(json.dumps(sys.argv[1:]) + {newline})",
                        "if not any(sys.argv[-1] in json.loads(line) for line in previous.splitlines()):",
                        f"    {save_notice}",
                    ))))

                    def interrupt_notice(operation: str, state: staff.ProfileNoticeState) -> None:
                        if state == staff.ProfileNoticeState.ACCEPTED:
                            path = self.staff_file.with_name(self.staff_file.name + "-profiles") / f"{operation}.json"
                            receipt = cast(dict[str, object], json.loads(path.read_text()))
                            self.assertEqual(receipt["notice"], "unsent")
                            self.assertEqual(len(self.messages()[notice_count:]), 1)
                            raise OSError("interrupt after notice acceptance")
                        record_delivery(operation, state)

                    with mock.patch.object(staff, "record_profile_transfer_delivery", side_effect=interrupt_notice):
                        failed = self.invoke(["apply", *args])
                    self.assertNotEqual(failed.returncode, 0)
                    self.assertIn("interrupt after notice acceptance", failed.stderr)
                    self.assert_ok(self.invoke(["verify", *args]))
                    first, retry = [cast(list[str], json.loads(line)) for line in attempts.read_text().splitlines()]
                    self.assertEqual(first, retry)
                    self.assertIn("--delivery-id", first)
                    self.assert_ok(self.invoke(["verify", *args]))
                    self.assertEqual(len(attempts.read_text().splitlines()), 2)
                else:
                    recovery = "verify" if stop_at == "staff" else "apply"
                    retry_args = [east.id, name, west.id] if stop_at == "staff" else args
                    retry = self.invoke([recovery, *retry_args])
                    self.assert_ok(retry)
                    if stop_at in ("staff id", "failed notice"):
                        self.assertIn("done", retry.stdout.splitlines())
                    self.assert_ok(self.invoke(["verify", *retry_args]))
                self.assertEqual(staff.by_id(row.id), moved)
                self.assertEqual(staff.by_id(neighbor.id), neighbor)
                current = registry_rows.values(models.read_text())
                self.assertNotIn(("roles", old), current)
                self.assertEqual(current.get(("roles", new)), None if stop_at == "inherited" else value)
                self.assertEqual(current[("roles", other)], neighbor_value)
                notices = self.messages()[notice_count:]
                self.assertEqual(len(notices), 1)
                self.assertEqual(notices[0][notices[0].index("--key") + 1], f"transfer:{row.id}:{west.id}")
                if stop_at == "live staff":
                    self.assertIn("--delivery-id", notices[0])
                if stop_at == "failed notice":
                    first = self.messages()[notice_count - 2]
                    self.assertNotEqual(notices[0][notices[0].index("--delivery-id") + 1],
                                        first[first.index("--delivery-id") + 1])
                result = subprocess.run(
                    [str(source / "scripts/lib/py"), "-c",
                     "import json, sys; from scripts.lib import models_registry as m; from scripts.production import staff; "
                     + "owner = m.resolve_profile_owner('unit', sys.argv[1], staff.snapshot()); "
                     + "profile = m.resolve_owned_profile(owner, m.launch_snapshot()); "
                     + "print(json.dumps([profile.key.removesuffix('.model'), profile.triple.value()]))", row.id],
                    cwd=source, env=self.env, capture_output=True, text=True, check=True, timeout=15)
                self.assertEqual(json.loads(result.stdout), ["unit", fallback] if stop_at == "inherited" else [new, value])
        before = models.read_bytes()
        self.assert_ok(self.transfer("apply"))
        self.assertEqual(models.read_bytes(), before)

    def test_named_profile_read_uses_staff_for_both_kinds(self) -> None:
        source = Path(__file__).resolve().parents[2]
        path = self.root / "profiles.conf"
        live = staff.rename(fixture_member("showrunner", name="fixture-live-profile").id, "i1716-live-profile").name
        test = fixture_member("test_showrunner", name="fixture-test-profile").name
        defaults = conf_fixture.TEST_CONFIG_DEFAULTS["models.conf"]
        self.write(path, f"{defaults}\n[roles]\nshowrunner.{live}=claude:sonnet:medium\n"
                   + f"showrunner.{test}=claude:opus:high\n")
        result = subprocess.run(
            [str(source / "scripts/lib/py"), "-c",
             "import json, sys; from scripts.lib import models_registry as m; "
             + "config = m.launch_snapshot(); loaded = lambda: 'scripts.production.staff' in sys.modules; "
             + "before = loaded(); live = m.resolve_profile('showrunner', sys.argv[1], '', '', '', config); "
             + "after_live = loaded(); test = m.resolve_profile('showrunner', sys.argv[2], '', '', '', config); "
             + "print(json.dumps([before, live.triple.value(), after_live, test.triple.value(), loaded()]))",
             live, test], cwd=source, env={**self.env, "MODELS_CONFIG_FILE": str(path)},
            text=True, capture_output=True, check=True, timeout=15)
        self.assertEqual(json.loads(result.stdout), [False, "claude:sonnet:medium", True, "claude:opus:high", True])

    def test_shared_transfer_keeps_the_registry_unlocked_during_git_network_calls(self) -> None:
        prefix = f"i1716-{self.root.parent.name}-2-shared"
        giving, receiving, name = (f"{prefix}-{part}" for part in ("east", "west", "comet"))
        east_doc = self.giving / f"{giving}.md"
        west_doc = self.receiving / f"{receiving}.md"
        self.write(east_doc, self.production_doc("demo", self.giving))
        self.write(west_doc, self.production_doc("other", self.receiving))
        east = fixture_member("showrunner", name=giving, doc=staff.LiveDoc("natedev", east_doc))
        west = fixture_member("showrunner", name=receiving, doc=staff.LiveDoc("natedev", west_doc))
        row = fixture_member("unit", name=name, parent=east.id)
        old, new = (f"unit.{parent}/{name}" for parent in (giving, receiving))
        path = self.giving / "config/models.conf"
        defaults = conf_fixture.TEST_CONFIG_DEFAULTS["models.conf"]
        value = "claude:sonnet:medium"
        self.write(path, f"{defaults}\n[roles]\n{old}={value}\n")
        _ = self.git("add", "config/models.conf")
        _ = self.git("commit", "-qm", "fixture profile")
        _ = self.git("push", "-q", "origin", "demo")
        self.env.update(MODELS_CONFIG_FILE=str(path), MODELS_CONFIG_PUBLISH="1")
        lock_path = self.giving / ".git/models-config.publish.lock"

        git = shutil.which("git")
        assert git is not None
        trace = self.root / "registry-network"
        journal_lock = self.root / "state/live-settings/waiting.lock"
        journal_trace = self.root / "registry-journal"
        probe = self.root / "bin/git"
        edit = f"designer.{prefix}=codex:astra:high\n"
        self.write(probe, f"#!{sys.executable}\n"
                   + "import fcntl, os, sys\nfrom pathlib import Path\n"
                   + "args = sys.argv[1:]\n"
                   + "if 'commit-tree' in args:\n"
                   + f"    with open({str(journal_lock)!r}, 'a') as lock:\n"
                   + "        try:\n"
                   + "            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                   + "            status = 'free'\n"
                   + "        except BlockingIOError:\n"
                   + "            status = 'held'\n"
                   + f"    with open({str(journal_trace)!r}, 'a') as log: print(status, file=log)\n"
                   + "for operation in ('fetch', 'ls-remote', 'push'):\n"
                   + "    if operation in args and 'origin' in args:\n"
                   + "        if os.environ.get('TRANSFER_TEST_EDIT') == '1':\n"
                   + f"            with open({str(lock_path)!r}, 'a') as lock:\n"
                   + "                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                   + f"            with open({str(trace)!r}, 'a') as log: print(operation, file=log)\n"
                   + "            if operation == 'push':\n"
                   + f"                with Path({str(path)!r}).open('a') as registry: registry.write({edit!r})\n"
                   + f"os.execv({git!r}, [{git!r}, *args])\n")
        probe.chmod(0o755)
        previous_path = self.env.get("PATH", os.defpath)
        self.env["PATH"] = str(probe.parent) + os.pathsep + previous_path
        self.env["TRANSFER_TEST_EDIT"] = "1"
        try:
            with mock.patch.object(models_registry, "DEFAULT_PATH", path):
                self.assert_ok(self.invoke(["apply", giving, name, receiving]))
        finally:
            del self.env["TRANSFER_TEST_EDIT"]
        self.assertEqual(trace.read_text().splitlines(), ["fetch", "ls-remote", "push"])
        self.assertEqual(journal_trace.read_text().splitlines(), ["held"])
        self.assertEqual(staff.by_id(row.id), replace(row, parent=staff.ReportsTo(west.id)))
        tip = self.git("rev-parse", "origin/demo")
        shared = registry_rows.values(self.git("show", f"{tip}:config/models.conf") + "\n")
        self.assertEqual(shared[("roles", new)], value)
        self.assertNotIn(("roles", old), shared)
        self.assertEqual(registry_rows.values(path.read_text())[("roles", f"designer.{prefix}")], "codex:astra:high")
        receipts = list(self.staff_file.with_name(self.staff_file.name + "-profiles").glob("*.json"))
        receipt = cast(dict[str, object], json.loads(receipts[0].read_text()))
        self.assertEqual(receipt["published_revision"], tip)
        prior = path.read_text()
        ordinary = "showrunner.fixture-live-profile=claude:opus:high\n"
        try:
            with (mock.patch.object(models_registry, "DEFAULT_PATH", path),
                  mock.patch.dict(os.environ, self.env, clear=True)):
                saved = models_registry.save_registry(path, prior, prior + ordinary, "fixture live profile")
        finally:
            self.env["PATH"] = previous_path
        self.assertEqual(saved.publication, models_registry.RegistryPublication.SHARED, saved.detail)
        self.assertEqual(journal_trace.read_text().splitlines(), ["held", "free"])
        shared = registry_rows.values(self.git("show", "origin/demo:config/models.conf"))
        self.assertEqual(shared["roles", "showrunner.fixture-live-profile"], "claude:opus:high")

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
