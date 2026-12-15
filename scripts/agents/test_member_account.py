"""Check the account selected for a member resume."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.accounts import accounts, role_map
from scripts.agents import member_account
from scripts.production import staff
from scripts.whoami import agent_accounts


class MemberAccountTests(unittest.TestCase):
    def test_resume_uses_the_test_route_even_with_a_live_home(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "groups.json"
        _ = path.write_text(json.dumps({"units": "claude2", "test": {"claude": "claude9", "codex": "codex9"}}))
        row = staff.StaffRow(staff.StaffId("fixture"), "test_unit", "i1716-fixture-unit", staff.STAFF_ROOT,
                             current_session=staff.StaffId(""), home=staff.SessionHome(root / ".claude2"))
        claude = accounts.NamedAccount("claude9", root / ".claude9")
        codex = accounts.CodexWorkersAccount("codex9", root / ".codex9")
        live = accounts.NamedAccount("claude2", root / ".claude2")
        with (patch.object(role_map, "groups_file", return_value=path),
              patch.object(role_map, "is_role_map_host", return_value=True),
              patch.object(accounts, "claude_account_dir", return_value=claude.dir),
              patch.object(agent_accounts, "codex_account_home", return_value=agent_accounts.CodexSetupHome(codex.label, codex.home)),
              patch.object(accounts, "role_account", return_value=live) as live_route):
            self.assertEqual(member_account.resume_account("claude", row), claude)
            self.assertEqual(member_account.resume_account("codex", row), codex)
            with self.assertRaisesRegex(role_map.RoleAccountUnavailable, "the claude test account is claude9"):
                _ = member_account.resume_account("claude", row, to=live)
            _ = path.write_text('{"test":{"claude":"claude9"}}')
            with self.assertRaisesRegex(role_map.RoleAccountUnavailable, "missing codex test account"):
                _ = member_account.resume_account("codex", row)
            live_route.assert_not_called()

            real = staff.StaffRow(staff.StaffId("real-fixture"), "unit", "fixture-unit", staff.STAFF_ROOT,
                                  current_session=staff.StaffId(""))
            self.assertEqual(member_account.resume_account("claude", real), live)
            live_route.assert_called_once_with("unit")
