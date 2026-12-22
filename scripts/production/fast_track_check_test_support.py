"""Provide the queue and recovery fixtures for fast-track checks."""
from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
import json
import os
from pathlib import Path
from typing import cast
from unittest.mock import patch

from scripts.build_queue import admission_client, admission_wire, placement
from scripts.build_targets import gate_targets
from scripts.lib import build_folders


@contextmanager
def fixture_queue() -> Generator[None]:
    def place(request: admission_wire.PlacementRequest) -> admission_wire.Assignment | admission_wire.PlacementWait:
        targets = request.identity.gate_targets
        configured = {"claude-aws", "mac-linux", "natedev"}
        if targets is None or not configured.issuperset(targets.names):
            raise AssertionError(f"Expected the configured gate targets: {targets}")
        if request.constraints.aws_only.pinned:
            raise AssertionError("Expected automatic gate placement without an AWS pin")
        candidates = request.constraints.candidates
        if tuple(candidate.destination.target for candidate in candidates) != targets.names:
            raise AssertionError(f"Expected candidates for the request's gate targets: {candidates}")
        candidate = next((candidate for candidate in candidates if candidate.destination.target == "claude-aws"), None)
        if candidate is None or candidate.destination.provider != "scaler":
            raise AssertionError(f"Expected an AWS scaler candidate: {candidates}")
        destination = candidate.destination
        if not isinstance(candidate.eligibility, placement.AllowedHost):
            raise AssertionError(f"The AWS target is not eligible: {candidate.eligibility}")
        control = Path(os.environ["FAST_TRACK_TEST_CONTROL"])
        if (control / "hold-placement").exists():
            _ = (control / "waiting-episode").write_text(request.episode)
            return admission_wire.PlacementWait(request.episode, request.since, 1, ())
        return admission_wire.Assignment(placement.PlacementAssignment(
            request.episode, "fixture-attempt", destination, request.constraints.source_key,
            request.owner, request.constraints.session, request.since,
        ))

    def cancel(request: admission_wire.CancelPlacement) -> admission_wire.Ok:
        control = Path(os.environ["FAST_TRACK_TEST_CONTROL"])
        if (control / "hold-placement").exists():
            _ = (control / "cancelled-episode").write_text(request.episode)
        return admission_wire.Ok()

    with (patch.object(gate_targets, "is_claude_gate_source", return_value=True),
          patch.object(admission_client, "acquire_placement", side_effect=place),
          patch.object(admission_client, "cancel_placement", side_effect=cancel),
          patch.object(admission_client, "_call", side_effect=AssertionError("Unexpected live queue request"))):
        yield


@contextmanager
def fixture_gate_recovery() -> Generator[None]:
    control = Path(os.environ["FAST_TRACK_TEST_CONTROL"])
    if not (control / "stall-gate").exists():
        yield
        return
    from scripts.production import gate

    recover = gate.recover_gate_directory

    def observe(directory: Path, *, own_directory: Path) -> None:
        record, = directory.glob("*.json")
        saved = cast(dict[str, str], json.loads(record.read_text()))
        tree = Path(saved["repo"])
        recover(directory, own_directory=own_directory)
        _ = (control / "copy-state-after-recovery").write_text(build_folders.build_folder_state(tree))

    with patch.object(gate, "recover_gate_directory", observe):
        yield
