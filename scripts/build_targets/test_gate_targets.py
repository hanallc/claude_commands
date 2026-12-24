"""Check gate refusals for missing target settings."""
from dataclasses import replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts.build_queue import admission_protocol as wire, placement
from scripts.build_queue.placement_test_support import (
    PlacementFixture, assignment_for, aws_gate_request, consume_permission, publish_candidate,
)
from scripts.build_targets import gate_targets, target_config
from scripts.lib import conf


class ScalerGateExclusionTests(unittest.TestCase):
    def test_names_each_missing_scaler_setting(self) -> None:
        entries = {
            "enabled.claude-aws": "on",
            "lanes.claude-aws.claude_commands": "8",
            "needs.claude-aws.claude_commands": "cpu",
            "cap.claude-aws.claude_commands": "0.80",
        }
        with TemporaryDirectory() as folder:
            path = Path(folder) / "build_targets.conf"
            target = target_config.ScalerTarget("claude-aws", path.with_name("cloud_gate.conf"))
            for missing in entries:
                with self.subTest(missing=missing):
                    _ = path.write_text("".join(f"{key}={value}\n" for key, value in entries.items() if key != missing))
                    self.assertIn(missing, gate_targets.scaler_gate_exclusion(conf.read(path), target))
    def test_placement_and_launch_name_each_missing_scaler_setting(self) -> None:
        for key in ("enabled", "lanes", "needs", "cap"):
            name = f"{key}.claude-aws"
            if key != "enabled":
                name += ".claude_commands"
            with (self.subTest(key=name), PlacementFixture() as fixture,
                  patch.dict(os.environ, {"BUILD_TARGETS_STATE_DIR": str(fixture.root / "queue-target-state")})):
                request = aws_gate_request(fixture)
                _ = publish_candidate(fixture, request)
                assignment = assignment_for(fixture, request)
                claim = placement.assigned_claim_reference(assignment)
                path = fixture.root / "build_targets.conf"
                original = path.read_text()
                self.assertIn(name + "=", original)
                _ = path.write_text("".join(line for line in original.splitlines(keepends=True)
                                            if not line.startswith(name + "=")))

                launch, = fixture.server.handle_request(consume_permission("missing-key", assignment, claim))
                assert isinstance(launch, wire.DispatchStatus), launch
                self.assertIn(name, launch.reason)
                candidate, = request.constraints.candidates
                waiting = replace(request, episode=request.episode + "-second")
                _ = publish_candidate(fixture, waiting)
                reply, = fixture.server.handle_request(waiting)
                if isinstance(reply, wire.PlacementWait):
                    reason = reply.eligibility[0].eligibility
                    assert not isinstance(reason, placement.AllowedHost), reason
                    self.assertIn(name, reason.reason)
                else:
                    assert isinstance(reply, wire.DispatchStatus), (reply, candidate.destination)
                    self.assertIn(name, reply.reason)
