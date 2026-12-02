"""Check the claim reply used by mirror removal."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from typing import cast
import unittest
from unittest import mock

from scripts.copies import copies
from scripts.mac_test import floor_claims, mac_test


class FloorClaimReplyTests(unittest.TestCase):
    def test_reply_includes_live_claim_holders_and_uses_the_submitting_session(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        limit = floor_claims.DIAGNOSTIC_FIELD_CHARS
        claims = (
            SimpleNamespace(scope=SimpleNamespace(name="hana"), record={
                "remote_host": "mac", "holder_session": "work\nholder\x1b", "submitting_session": "submitter",
                "what": "mac-linux\ttest-affected\x00 " + "w" * limit,
            }),
            SimpleNamespace(scope=SimpleNamespace(name="scripts"), record={
                "pid": os.getpid(), "submitting_session": "s" * (limit + 1), "what": "gate tests",
            }),
            SimpleNamespace(scope=SimpleNamespace(name="ended"), record={
                "pid": 1, "submitting_session": "ended-holder", "what": "ended tests",
            }),
        )
        output = io.StringIO()
        mirror = floor_claims.HeldMirror(floor_claims.MirrorIdentity("mac", "mirror"), "mirror\nholder\x1b")
        with (mock.patch.object(mac_test, "state_paths", return_value=mac_test.StatePaths(root)),
              mock.patch.object(mac_test, "read_claims", return_value=claims),
              mock.patch.object(mac_test, "read_lost_mac_fences", return_value=()),
              mock.patch.object(copies, "held_remote_mirrors", return_value=(mirror,)),
              mock.patch.object(os, "kill", side_effect=(None, ProcessLookupError)),
              redirect_stdout(output)):
            self.assertEqual(floor_claims.serve(), 0)
        self.assertEqual(cast(object, json.loads(output.getvalue())), {
            "repositories": ["hana", "scripts"],
            "mirrors": [{"host": "mac", "path": "mirror", "session": "mirror holder"}],
            "holders": {
                "hana": {"session": "work holder", "what": ("mac-linux test-affected " + "w" * limit)[:limit]},
                "scripts": {"session": "s" * limit, "what": "gate tests"},
            },
        })
