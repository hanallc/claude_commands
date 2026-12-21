"""Bind legacy source fixtures to the one staff fixture, without the rename fixture imports."""
from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import cast
from contextlib import AbstractContextManager
from unittest import mock

from scripts.agents import remote
from scripts.lib import git_files
from scripts.lib.main_push_lock import merge_lock
from scripts.production import session_staff, showrunners, staff, tidy_wrapped, unit_config, unit_lookup, unit_move, unit_names
from scripts.production.production_doc import Production, production_field, read_production
from scripts.production.staff_test_support import StaffTestCase, fixture_member, isolated_source_readers

# The staff fixture suppresses live discovery. These lifecycle fixtures provide
# their own fake host and session records, which the original readers must see.
FIXTURE_SOCKET_FOR = showrunners.socket_for
FIXTURE_LABELED_SESSIONS = unit_lookup.labeled_sessions


EMPTY_LOCATIONS: Mapping[tuple[str, str], Path] = {}


def bind_staff_fixture(case: StaffTestCase, environment: dict[str, str], members: dict[str, tuple[str, ...]],
                       *, locations: Mapping[tuple[str, str], Path] = EMPTY_LOCATIONS,
                       plans: Mapping[tuple[str, str], Path] = EMPTY_LOCATIONS) -> None:
    """Bind legacy source fixtures to the one staff fixture and seed their members."""
    case.staff_file = case.root / "state/staff/staff.json"
    environment.update(STAFF_FILE=str(case.staff_file), STAFF_TEST_OWNER_FILE=str(case.staff_file))
    _ = case.enterContext(cast(AbstractContextManager[object], mock.patch.dict(os.environ, environment)))
    from scripts.message import review_hold, send
    from scripts.production.staff_test_support import guard_unread_notices

    _ = case.enterContext(mock.patch.object(send, "STATE", review_hold.message_state_directory()))
    guard_unread_notices(case, case.root)
    _ = case.enterContext(isolated_source_readers())
    for name, attribute, reader in (
        ("scripts.production.showrunners", "socket_for", FIXTURE_SOCKET_FOR),
        ("unit_lookup", "labeled_sessions", FIXTURE_LABELED_SESSIONS),
        ("scripts.production.unit_lookup", "labeled_sessions", FIXTURE_LABELED_SESSIONS),
    ):
        module = sys.modules.get(name)
        if module is not None:
            _ = case.enterContext(cast(AbstractContextManager[object], mock.patch.object(module, attribute, reader)))
    if members:
        state = Path(environment["SHOWRUNNER_STATE_DIR"])
        with mock.patch.object(tidy_wrapped, "STATE_DIR", state), unit_move.production_lock():
            pass
    productions: dict[str, Production] = {}
    for production_name in members:
        candidates = [path for path in sorted(case.root.rglob(f"{production_name}-production.md"))
                      if git_files.head(git_files.at(session_staff.showrunner_folder(path))) == git_files.OnBranch(
                          production_field(path.read_text().splitlines(), "Merge branch"))]
        case.assertEqual(len(candidates), 1, f"{production_name}: expected one production document")
        _ = fixture_member("showrunner", name=production_name,
                           doc=staff.LiveDoc(remote.local_machine(), candidates[0]))
        production = read_production(production_name)
        productions[production_name] = production
        with merge_lock(production.checkout, production_name):
            pass
    with staff.operation():
        for production_name, units in members.items():
            production = productions[production_name]
            row = fixture_member("showrunner", name=production_name,
                                 doc=staff.LiveDoc(remote.local_machine(), production.doc))
            for unit in units:
                name = unit_names.name(unit)
                tree = locations[(production_name, unit)]
                _ = fixture_member("unit", name=name, parent=row.id,
                                   worktree=staff.PresentWorktree(remote.local_machine(), tree))
                if not tree.is_dir():
                    continue
                plan = plans.get((production_name, unit))
                mode = unit_config.StandbyPlan() if plan is None else unit_config.PlanFile(plan)
                _ = unit_config.write(tree, unit_config.UnitConfig(mode, unit_config.NoAppPort(), ()))
