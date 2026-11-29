"""Queue view replies, which carry admission records.

Admission and release callers do not load this module, so they start without the records.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from scripts.build_queue import admission_records as records
from scripts.build_queue import cloud_progress, progress_profile
from scripts.build_queue.admission_wire import REPLY_TYPES, CloudPlace, CloudSlotWait, Identity, Owner


@dataclass(frozen=True)
class CloudRow:
    """The cloud queue row holds caller identity, placement, progress, and wait state."""
    owner: Owner
    identity: Identity
    place: CloudPlace
    since: float
    started_at: float
    progress: cloud_progress.CloudProgress | cloud_progress.NoCloudProgress
    counter: progress_profile.ProgressCounter | progress_profile.NoCounter
    wait: CloudSlotWait | records.ReadyForAdmission


@dataclass(frozen=True)
class CloudQueueRead(records.QueueRead):
    """The queue reading includes cloud rows, slot capacity, used slots, and stale push counts."""
    cloud: tuple[CloudRow, ...] = ()
    cloud_slots: int = 0
    cloud_gate_stale_pushes: int = field(kw_only=True)
    # Used slots count cloud places and current scaler assignments, as admission counts them.
    cloud_slots_used: int = field(default=0, kw_only=True)


@dataclass(frozen=True)
class ViewReply:
    """The reply holds the local or cloud queue reading."""
    reading: records.QueueRead | CloudQueueRead


@dataclass(frozen=True)
class ExplainReply:
    """The reply holds the queue explanation and configuration diagnostics."""
    explanation: records.QueueExplanation
    diagnostics: tuple[records.ConfigurationDiagnostic, ...] = ()


@dataclass(frozen=True)
class MineReply:
    """The reply holds the queue reading requested by a session."""
    reading: records.QueueRead | CloudQueueRead


Profile = records.StepProfile | records.ProgramProfile

ALL_REPLIES: dict[str, type] = {**REPLY_TYPES, "view": ViewReply, "explain": ExplainReply, "mine": MineReply}
