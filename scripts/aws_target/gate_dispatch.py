"""Bind one queue claim to its AWS accounting folders and settle its dispatch from local evidence."""
from __future__ import annotations

from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import sys
import time
from typing import TYPE_CHECKING, Literal, cast

from scripts.aws_target.ledger import (
    CostLedger, GateAbsent, GateLaunchPending, GateTerminated, LedgerLockBusy, LedgerLockDeadline, LedgerUnavailable,
    gate_is_open, mapping, text,
)
from scripts.build_queue import placement, snapshot_codec
from scripts.lib import conf
from scripts.lib.atomic_file import create_text_atomic, sync_folder, write_text_atomic
from scripts.lib.file_lock import LockResult, exclusive
from scripts.lib.process_stop import GateController

from scripts.aws_target.controller_lock import ledger_writer

if TYPE_CHECKING:
    from collections.abc import Collection

LEDGER_WRITER_PROTOCOL = 3
# The queue folder names each claim journal aws-gate-<claim id>.json and each request file aws-gate-request-<key>.json.
JOURNAL_PREFIX = 'aws-gate-'
REQUEST_PREFIX = 'aws-gate-request-'


def gate_dispatch_binding_path(sidecar: Path) -> Path:
    """Locate the queue's AWS binding beside the placement progress file."""
    return sidecar.with_name(sidecar.name + '.aws-dispatch.json')


@dataclass(frozen=True)
class GateDispatchBinding:
    """Identify the queue journal and AWS accounting directory for one claim."""
    claim: placement.ProviderClaimReference
    journal: Path
    directory: Path
    registry: Path
    account_settings: Path

    def publish(self, path: Path) -> None:
        content = json.dumps(snapshot_codec.snapshot_value(self)) + '\n'
        try:
            saved = self.read(path)
        except FileNotFoundError:
            if create_text_atomic(path, content):
                return
            saved = self.read(path)
        if saved == self:
            return
        if (saved.claim.episode != self.claim.episode or saved.claim.attempt == self.claim.attempt
                or saved.journal.parent != self.journal.parent
                or not GateDispatchJournal(saved.journal).previous_dispatch_closed(saved)):
            raise LedgerUnavailable('The AWS placement binding differs from the queue assignment')
        write_text_atomic(path, content)

    @staticmethod
    def read(path: Path) -> GateDispatchBinding:
        return cast(GateDispatchBinding, snapshot_codec.parse_snapshot_value(
            cast(object, json.loads(path.read_text())), GateDispatchBinding))


GateDispatchSettlement = Literal["no launch", "launch ended"]
# The worker saves one of these statuses in outcome.json when it refuses a request before launch.
# The request or the tested tree is at fault, so the run ends.
RUN_WORD_REFUSED = "run word refused"
# AWS is at fault, so AWS cannot take this run, and the other machines still can.
AWS_CLOSED = "aws closed"


@dataclass(frozen=True)
class NoWorkerRefusal:
    """The worker result has no final refusal, or the result file is absent."""


def worker_refusal(folder: Path) -> placement.AttemptCancelled | placement.PrelaunchRefused | NoWorkerRefusal:
    """Read the worker result for a refusal that ends the run or closes AWS to the run."""
    path = folder / 'outcome.json'
    try:
        outcome = mapping(cast(object, json.loads(path.read_text())))
        status = text(outcome, 'status')
        if status == RUN_WORD_REFUSED:
            return placement.AttemptCancelled(text(outcome, 'reason'))
        if status == AWS_CLOSED:
            return placement.PrelaunchRefused(text(outcome, 'reason'), "aws_closed")
    except FileNotFoundError:
        return NoWorkerRefusal()
    except (OSError, ValueError, RecursionError) as error:
        return placement.AttemptCancelled(
            f'The AWS worker result at {path} is unreadable: {error}. The queue gives no replacement.')
    return NoWorkerRefusal()


@dataclass(frozen=True)
class GateDispatchRecord:
    """Bind the service folders to the exact queue claim and caller."""
    binding: GateDispatchBinding
    holder: placement.ClaimHolderIdentity
    state: Literal["prelaunch"] | GateDispatchSettlement = "prelaunch"
    folders: tuple[Path, ...] = ()


def _gate_dispatch_text(record: GateDispatchRecord) -> str:
    return json.dumps(snapshot_codec.snapshot_value(record), sort_keys=True) + '\n'


@dataclass(frozen=True)
class GateDispatchJournal:
    """Use the path the queue assigned to this gate."""
    path: Path

    def read(self) -> GateDispatchRecord:
        return cast(GateDispatchRecord, snapshot_codec.parse_snapshot_value(
            cast(object, json.loads(self.path.read_text())), GateDispatchRecord))

    def begin(self, binding: GateDispatchBinding, holder: placement.ClaimHolderIdentity) -> None:
        """Persist the caller before it requests launch permission."""
        fresh = GateDispatchRecord(binding, holder)
        if not create_text_atomic(self.path, _gate_dispatch_text(fresh)):
            saved = self.require_open(binding.claim, holder)
            if saved.binding != binding:
                raise LedgerUnavailable('The AWS journal names a different binding')
            sync_folder(self.path.parent)

    def require_open(self, claim: placement.ProviderClaimReference,
                     holder: placement.ClaimHolderIdentity) -> GateDispatchRecord:
        record = self.read()
        if (record.binding.claim, record.holder) != (claim, holder):
            raise LedgerUnavailable('The AWS journal names a different claim or caller')
        if record.state != "prelaunch":
            raise LedgerUnavailable('The AWS dispatch is closed')
        return record

    def lock(self, *, wait: bool = True) -> AbstractContextManager[LockResult]:
        return exclusive(self.path.with_suffix('.lock'), wait=wait)

    def remove(self) -> bool:
        """Remove the journal and its lock file of a closed dispatch; False while another process holds the lock."""
        lock_path = self.path.with_suffix('.lock')
        with self.lock(wait=False) as access:
            if access is LockResult.BUSY:
                return False
            self.path.unlink(missing_ok=True)
            # exclusive() opens the path again when its holder removed the file, so the lock stays safe.
            lock_path.unlink(missing_ok=True)
        return True

    def register(self, claim: placement.ProviderClaimReference, holder: placement.ClaimHolderIdentity,
                 folder: Path) -> None:
        """Persist a service folder before the service can start."""
        with self.lock():
            record = self.require_open(claim, holder)
            if folder not in record.folders:
                write_text_atomic(self.path, _gate_dispatch_text(replace(record, folders=(*record.folders, folder))))

    def previous_dispatch_closed(self, binding: GateDispatchBinding) -> bool:
        try:
            record = self.read()
        except FileNotFoundError:
            # The queue removes a journal only after it forgets the closed episode.
            return True
        if record.binding != binding:
            raise LedgerUnavailable('The saved AWS request names a different dispatch')
        if record.state == "prelaunch":
            return False
        sync_folder(self.path.parent)
        return True

    def settle(self, claim: placement.ProviderClaimReference, holder: placement.ClaimHolderIdentity) -> GateDispatchSettlement | placement.DispatchPathPending:
        """Use only local evidence to close a dispatch and fence its workers."""
        try:
            with self.lock(wait=False) as access, ExitStack() as writers:
                if access is LockResult.BUSY:
                    return placement.DispatchPathPending('The AWS worker holds the dispatch lock')
                record = self.read()
                if (record.binding.claim, record.holder) != (claim, holder):
                    raise LedgerUnavailable('The AWS journal names a different claim or caller')
                _ = writers.enter_context(ledger_writer(record.binding.directory))
                if record.state != "prelaunch":
                    sync_folder(self.path.parent)
                    return record.state
                try:
                    controller_pending = any(controller for folder in record.folders
                                             for controller in GateController.pending_in(folder))
                except (OSError, ValueError, RecursionError) as error:
                    print(f'Gate controller evidence is unavailable. {error}', file=sys.stderr, flush=True)
                    controller_pending = True
                if controller_pending:
                    return placement.DispatchPathPending('launch settlement is pending')
                state: GateDispatchSettlement = "no launch"
                if record.folders:
                    book = CostLedger(record.binding.directory)
                    saved_ledger = book.path.exists()
                    lock_wait = None
                    for folder in record.folders:
                        # Read only this attempt's booking: the queue loop runs settle, and the whole history is large.
                        reservation = book.read_gate_booking(folder.name) if saved_ledger else None
                        try:
                            launch = mapping(cast(object, json.loads((folder / 'launch.json').read_text())))
                        except FileNotFoundError:
                            launch = {}
                        if reservation is not None and gate_is_open(reservation):
                            if (not isinstance(reservation.state, GateLaunchPending) or reservation.client_token
                                    or 'arguments' in launch or 'instance' in launch):
                                return placement.DispatchPathPending(f'AWS launch {folder.name} remains open')
                            request = mapping(cast(object, json.loads((folder / 'request.json').read_text())))
                            if request.get('attempt') != folder.name:
                                raise LedgerUnavailable('The AWS service folder names a different attempt')
                            if lock_wait is None:
                                config = conf.read_or_repository('build_admission')
                                lock_wait = LedgerLockDeadline(time.monotonic() + config.number('program_stop_seconds'),
                                                               config.number('program_sample_seconds'))
                            try:
                                book.resolve_gate(folder.name, GateAbsent(int(time.time())),
                                    expected_owner=reservation.owner, unsent_client_token='', lock_wait=lock_wait,
                                    settings_path=record.binding.account_settings)
                            except LedgerLockBusy as error:
                                return placement.DispatchPathPending(f'AWS launch {folder.name} remains open. {error}')
                        if reservation is not None and isinstance(reservation.state, GateTerminated):
                            state = "launch ended"
                        if 'instance' in launch:
                            state = "launch ended"
                        if reservation is None and ('arguments' in launch or 'instance' in launch):
                            return placement.DispatchPathPending(f'AWS launch {folder.name} has no confirmed end')
                    if book.path.exists():
                        sync_folder(book.directory)
                write_text_atomic(self.path, _gate_dispatch_text(replace(record, state=state)))
                return state
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
            return placement.DispatchPathPending(f'Local AWS dispatch evidence is unavailable. {error}')


def _named_claim(path: Path) -> str | None:
    """Give the claim id of a journal or request file; None for a request file that is gone."""
    if not path.name.startswith(REQUEST_PREFIX):
        return path.stem.removeprefix(JOURNAL_PREFIX)
    try:
        return GateDispatchBinding.read(path).claim.claim_id
    except FileNotFoundError:
        return None


def remove_unheld_files(folder: Path, held: Collection[str]) -> int:
    """Remove each journal, request and lock file whose claim id is not in held; a busy lock keeps its files."""
    with os.scandir(folder) as entries:
        names = {Path(entry.name).stem for entry in entries
                 if entry.name.startswith(JOURNAL_PREFIX) and entry.name.endswith(('.json', '.lock'))}
    removed = 0
    for name in sorted(names):
        path, lock_path = folder / f'{name}.json', folder / f'{name}.lock'
        try:
            with exclusive(lock_path, wait=False) as access:
                if access is LockResult.BUSY or _named_claim(path) in held:
                    continue
                path.unlink(missing_ok=True)
                # exclusive() opens the path again when its holder removed the file, so the lock stays safe.
                lock_path.unlink(missing_ok=True)
                removed += 1
        except (OSError, ValueError) as error:
            print(f'The AWS gate file {path.name} stays. {error}', file=sys.stderr, flush=True)
    return removed
