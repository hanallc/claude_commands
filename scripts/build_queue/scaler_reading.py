"""Read AWS availability and check AWS spending in child processes of the admission service.

The child processes keep AWS reads outside the admission service's Python lock.
The spending child retains the inputs and results it can reuse.
"""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from importlib import import_module
import os
from pathlib import Path
import pickle
import subprocess
import sys
import threading
import time
from typing import IO, TYPE_CHECKING, Protocol, cast

from scripts.aws_target.daily_limit import COUNTED_IN_DAILY_LIMIT, DailyLimitScope
from scripts.aws_target.gate_pin import NO_PIN, GatePin
from scripts.build_queue import placement
from scripts.production.gate_routes import SuiteMode

if TYPE_CHECKING:
    from scripts.aws_target.gate_dispatch import GateDispatchBinding
    from scripts.aws_target.ledger import GateReservation, GateSpendingReader
    from scripts.lib import conf

PROVIDER_MODULE = "scripts.aws_target.gate_availability"
UNAVAILABLE_PROVIDER = "AWS availability is unavailable"
SPENDING_UNAVAILABLE = "AWS spending evidence is unavailable."
_PYTHON = Path(__file__).resolve().parents[1] / "lib" / "py"

type Eligibility = placement.AllowedHost | placement.TemporaryExclusion | placement.EvidenceNeeded


class _Provider(Protocol):
    def availability(self, *, mode: SuiteMode, daily_limit: DailyLimitScope, pin: GatePin
                     ) -> placement.Available | placement.Unavailable | placement.EvidenceNeeded: ...


@dataclass(frozen=True)
class _AvailabilityRequest:
    mode: SuiteMode
    daily_limit: DailyLimitScope
    pin: GatePin


@dataclass(frozen=True)
class _SpendingRequest:
    bindings: tuple[GateDispatchBinding, ...]
    now: int
    daily_limit: DailyLimitScope
    run: placement.SpendingRun


@dataclass(frozen=True)
class _Failure:
    """A fault in the child gives an error in place of an answer."""
    error: str


class ScalerReadingFailed(Exception):
    """The child process gave no answer."""


def no_answer_in(seconds: float) -> str:
    """Name the time limit that ended a child without an answer."""
    return f"the AWS child process gave no answer in {seconds:g} s"


def _hana_booking(values: conf.ConfigRead, gate: GateReservation, now: int) -> GateReservation:
    """Give the booking of one Hana step: the highest price cap of a Hana type for its full booked time."""
    from scripts.aws_target.gpu_size_trial import HANA_EXPIRY_MARGIN_SECONDS
    from scripts.aws_target.hana_placement_adapter import hana_spot_prices

    caps = [cap for gpu_tests in (True, False) for cap in hana_spot_prices(values, gpu_tests=gpu_tests).values()]
    if not caps:
        raise ValueError("No Hana type has a price cap")
    return replace(gate, expires=now + values.whole("hana_gpu_lifetime_minutes") * 60 + HANA_EXPIRY_MARGIN_SECONDS,
                   usd_per_hour=max(caps))


def aws_gate_spending(bindings: tuple[GateDispatchBinding, ...], now: int, *,
                      daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT,
                      run: placement.SpendingRun = placement.SpendingRun.GATE,
                      spending_reader: GateSpendingReader | None = None) -> Eligibility:
    """Check one more AWS run against the open bookings and the granted gates that their workers have yet to book.

    The granted gates count toward the daily limit; the one more run has the daily limit scope and the booking of its kind.

    A cost file that changes during the check gives no answer: the service starts a new check after one waiting pass.
    """
    from scripts.aws_target import gate_dispatch, ledger as aws_ledger
    from scripts.aws_target.config import account_settings_path
    from scripts.build_targets import target_config
    from scripts.lib import conf

    try:
        reader = spending_reader or aws_ledger.GateSpendingReader(target_config.ssh_target_state_directory("aws").resolve())
        with reader.locked_snapshot() as snapshot:
            evidence = snapshot.evidence
            booked = {row.attempt for row in evidence.gate_reservations if aws_ledger.gate_is_open(row)}
            values = conf.read_or_repository("cloud_gate")
            granted = aws_ledger.gate_booking(values, "placement-preview", now, now + values.whole("lifetime_minutes") * 60)
            added: list[aws_ledger.GateReservation] = []
            for binding in bindings:
                try:
                    record = gate_dispatch.GateDispatchJournal(binding.journal).read()
                except FileNotFoundError:
                    pass
                else:
                    if record.binding != binding:
                        raise ValueError("The AWS journal names a different binding")
                    if record.state != "prelaunch" or any(folder.name in booked for folder in record.folders):
                        continue
                added.append(replace(granted, attempt=binding.claim.claim_id))
            requested = _hana_booking(values, granted, now) if run is placement.SpendingRun.HANA else granted
            evidence.gate_reservations.extend(added)
            reason = reader.gate_booking_refusal(snapshot, account_settings_path(),
                                                replace(requested, daily_limit=daily_limit), ledger_locked=True,
                                                added=tuple(added))
    except aws_ledger.SpendingInputsChanged as error:
        return placement.EvidenceNeeded(str(error))
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as error:
        return placement.TemporaryExclusion(f"{SPENDING_UNAVAILABLE} {error}")
    return placement.TemporaryExclusion(reason) if reason else placement.AllowedHost()


def start_limit_notice_delivery(answer: Eligibility, now: float) -> None:
    """Start delivery for a saved refusal after the spending check returns."""
    if not isinstance(answer, placement.TemporaryExclusion):
        return
    from scripts.aws_target.ledger import LIMIT_REASONS, CostLedger

    if answer.reason in LIMIT_REASONS:
        from scripts.aws_target.config import account_settings_path
        from scripts.build_targets import target_config

        book = CostLedger(target_config.ssh_target_state_directory("aws"))
        book.start_limit_notice_delivery(account_settings_path(), now)


class _Child:
    """Keep one child process that answers one request at a time, each within the time limit of one AWS call."""

    def __init__(self, provider_module: str, answer_limit: Callable[[], float]) -> None:
        self.provider_module: str = provider_module
        self.answer_limit: Callable[[], float] = answer_limit
        self.lock: threading.Lock = threading.Lock()
        self.process: subprocess.Popen[bytes] | None = None
        self.closed: threading.Event = threading.Event()

    def ask(self, request: _AvailabilityRequest | _SpendingRequest) -> Eligibility:
        """Send one request and wait for its answer without the Python lock of the service."""
        with self.lock:
            if self.closed.is_set():
                raise ScalerReadingFailed("the admission service is closing")
            if self.process is None or self.process.poll() is not None:
                if self.process is not None:
                    _end(self.process)
                # close_fds keeps the listening socket of the service out of the child.
                self.process = subprocess.Popen([str(_PYTHON), "-m", __name__, self.provider_module],
                                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, close_fds=True)
                if self.closed.is_set():
                    # close() ran while this request started the child.
                    _end(self.process)
            process = self.process
            limit = self.answer_limit()
            # A child without an answer in the limit ends, so its pipe read returns and the next request starts a new child.
            expired = threading.Event()

            def expire() -> None:
                expired.set()
                _ = process.kill()

            late = threading.Timer(limit, expire)
            late.daemon = True
            late.start()
            try:
                pickle.dump(request, cast(IO[bytes], process.stdin))
                cast(IO[bytes], process.stdin).flush()
                answer = cast(Eligibility | _Failure, pickle.load(cast(IO[bytes], process.stdout)))
            except Exception as error:
                # After any fault the pipe can hold a part of a request, so the child ends.
                late.cancel()
                late.join()
                _end(process)
                if expired.is_set():
                    raise ScalerReadingFailed(no_answer_in(limit)) from error
                raise ScalerReadingFailed(str(error) or "the AWS process ended") from error
            late.cancel()
        if isinstance(answer, _Failure):
            raise ScalerReadingFailed(answer.error)
        return answer

    def close(self) -> None:
        self.closed.set()
        process = self.process
        if process is not None:
            _end(process)


class ScalerChild:
    """Read AWS availability in one child process and check AWS spending in a second one."""

    def __init__(self, provider_module: str = PROVIDER_MODULE, *, answer_limit: Callable[[], float]) -> None:
        self.availability: _Child = _Child(provider_module, answer_limit)
        # A spending check never waits for an availability reading of an evidence worker.
        self.spending_child: _Child = _Child(provider_module, answer_limit)
        self.spending_thread: ThreadPoolExecutor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="aws-spending")

    def read(self, mode: SuiteMode, daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT,
             pin: GatePin = NO_PIN) -> Eligibility:
        """Read AWS availability on the calling evidence worker."""
        answer = self.availability.ask(_AvailabilityRequest(mode, daily_limit, pin))
        start_limit_notice_delivery(answer, time.time())
        return answer

    def spending(self, bindings: tuple[GateDispatchBinding, ...], now: int,
                 wake: Callable[[], None], daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT,
                 run: placement.SpendingRun = placement.SpendingRun.GATE) -> Future[Eligibility]:
        """Start one spending check and return at once; wake runs when the answer is ready."""
        started = time.monotonic()

        def answer_ready(done: Future[Eligibility]) -> None:
            wake()
            if not done.cancelled():
                start_limit_notice_delivery(done.result(), now + (time.monotonic() - started))

        future = self.spending_thread.submit(self._spending, bindings, now, daily_limit, run)
        future.add_done_callback(answer_ready)
        return future

    def _spending(self, bindings: tuple[GateDispatchBinding, ...], now: int, daily_limit: DailyLimitScope,
                  run: placement.SpendingRun) -> Eligibility:
        try:
            return self.spending_child.ask(_SpendingRequest(bindings, now, daily_limit, run))
        except Exception as error:
            # Each fault refuses the AWS gate, so the loop thread never gets an exception from the answer.
            return placement.TemporaryExclusion(f"{SPENDING_UNAVAILABLE} {str(error) or type(error).__name__}")

    def close(self) -> None:
        """End both children at once; a request that waits on one then fails."""
        self.availability.close()
        self.spending_child.close()
        self.spending_thread.shutdown(wait=True, cancel_futures=True)


def _end(process: subprocess.Popen[bytes]) -> None:
    # The kill comes first, so a request that waits on the pipe returns before the pipe closes.
    _ = process.kill()
    for stream in (process.stdin, process.stdout):
        if stream is not None:
            stream.close()
    _ = process.wait()


def _answer(provider: _Provider, request: _AvailabilityRequest | _SpendingRequest,
            spending_reader: GateSpendingReader | None) -> Eligibility | _Failure:
    try:
        if isinstance(request, _SpendingRequest):
            return aws_gate_spending(request.bindings, request.now, daily_limit=request.daily_limit, run=request.run,
                                     spending_reader=spending_reader)
        try:
            result = provider.availability(mode=request.mode, daily_limit=request.daily_limit, pin=request.pin)
        except AttributeError:
            return placement.TemporaryExclusion(UNAVAILABLE_PROVIDER)
    except Exception as error:
        return _Failure(str(error) or type(error).__name__)
    if isinstance(result, placement.Available):
        return placement.AllowedHost()
    if isinstance(result, placement.EvidenceNeeded):
        return result
    return placement.TemporaryExclusion(result.reason)


def main() -> int:
    # The answers use a copy of stdout, so text that the provider prints goes to stderr and never into an answer.
    answers = os.fdopen(os.dup(1), "wb")
    _ = os.dup2(2, 1)
    requests = sys.stdin.buffer
    provider = cast(_Provider, cast(object, import_module(sys.argv[1])))
    spending_reader: GateSpendingReader | None = None
    while True:
        try:
            request = cast(_AvailabilityRequest | _SpendingRequest, pickle.load(requests))
        except EOFError:
            # The service closed the pipe: it stops or reloads.
            return 0
        if isinstance(request, _SpendingRequest) and spending_reader is None:
            from scripts.aws_target.ledger import GateSpendingReader
            from scripts.build_targets import target_config

            spending_reader = GateSpendingReader(target_config.ssh_target_state_directory("aws"))
        pickle.dump(_answer(provider, request, spending_reader), answers)
        answers.flush()


if __name__ == "__main__":
    # The requests unpickle as classes of the named module, so the loop runs there and not in __main__.
    from scripts.build_queue import scaler_reading
    raise SystemExit(scaler_reading.main())
