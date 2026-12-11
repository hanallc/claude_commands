"""Check a saved AWS gate request holder and its result.

The cloud gate controller and the cloud_gate.py --check-request command use it.
"""
from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from scripts.aws_target import gate_box, gate_dispatch, ledger
from scripts.aws_target.gate_availability import read
from scripts.build_queue import placement
from scripts.buildlog import store
from scripts.lib.process_start import Started, Unreadable, process_start
from scripts.production import gate


@dataclass(frozen=True)
class CloudCompleted:
    run: gate.GateRun


def dispatch_holder_ended(holder: placement.ClaimHolderIdentity) -> bool:
    if holder.host != store.host_name():
        return False
    current = process_start(holder.pid)
    return not (isinstance(current, Unreadable)
                or isinstance(current, Started) and current.start == holder.start_time)


@dataclass(frozen=True)
class AwsGateRequestWait:
    claim_id: str
    record_path: Path


def check_aws_gate_request(state: AwsGateRequestWait) -> tuple[
        gate_dispatch.GateDispatchRecord, CloudCompleted | Literal['still live', 'ended with no result']]:
    """Check the saved holder and its result without taking a lock."""
    journal = gate_dispatch.GateDispatchJournal(state.record_path)
    record = journal.read()
    ended = record.state != 'prelaunch' or dispatch_holder_ended(record.holder)
    if ended and record.state == 'prelaunch':
        # Read the final folder list after the caller exits.
        record = journal.read()
    if record.binding.claim.claim_id != state.claim_id:
        raise ledger.LedgerUnavailable('The saved AWS request names a different dispatch')
    if record.folders:
        current = record.folders[0].parent / f'{state.claim_id}.json'
        with suppress(FileNotFoundError):
            result = read(current).get('result')
            if result is not None:
                return record, CloudCompleted(gate_box.decode_run(result))
    return record, 'ended with no result' if ended else 'still live'
