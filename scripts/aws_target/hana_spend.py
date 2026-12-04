"""Reserve Hana spending before a controller delivers a guest permit."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from threading import Lock
import time
from zoneinfo import ZoneInfo

from scripts.aws_target import hana_guest, ledger, remote
from scripts.aws_target.config import AwsOn, aws_switch
from scripts.lib import conf


@dataclass(frozen=True)
class StartPermitSettings:
    enabled: bool
    region: str
    instance_type: str
    fallback_instance_types: tuple[str, ...]
    spot_max_usd_per_hour: Decimal
    root_gib: int
    data_gib: int
    daily_budget_usd: Decimal
    gp3_usd_per_gib_month: Decimal
    permit_max_seconds: int

    @property
    def storage_usd_per_month(self) -> Decimal:
        return (self.root_gib + self.data_gib) * self.gp3_usd_per_gib_month


@dataclass(frozen=True)
class PermitSettings(StartPermitSettings):
    guard_grace_seconds: int


def _positive_amount(value: str) -> Decimal:
    amount = conf.decimal(value)
    if amount <= 0:
        raise ValueError('expected a positive amount')
    return amount


def read_fallback_instance_types(configuration: conf.ConfigRead, instance_type: str) -> tuple[str, ...]:
    def fallback_types(value: str) -> tuple[str, ...]:
        types = tuple(item.strip() for item in value.split(','))
        if not all(types) or len(set((instance_type, *types))) != 1 + len(types):
            raise ValueError('expected distinct types and no empty items')
        return types

    return configuration.value('fallback_instance_types', fallback_types)


def _read_start_settings(configuration: conf.ConfigRead, *, enabled: bool, permit_max_seconds: int
                         ) -> StartPermitSettings:
    instance_type = configuration.text('instance_type')
    return StartPermitSettings(enabled, configuration.text('region'), instance_type,
        read_fallback_instance_types(configuration, instance_type),
        configuration.value('spot_max_usd_per_hour', _positive_amount),
        configuration.value('root_gib', conf.positive_whole), configuration.value('data_gib', conf.positive_whole),
        configuration.value('daily_budget_usd', _positive_amount),
        configuration.value('gp3_usd_per_gib_month', _positive_amount), permit_max_seconds)


def _hana_on() -> bool:
    """Check the target switch and the lane for new Hana work."""
    from scripts.build_targets import target_config

    return (isinstance(aws_switch("hana-aws"), AwsOn)
            and not isinstance(target_config.lane_limit(conf.read("build_targets"), "hana-aws", "hana"),
                               target_config.ClosedLane))


def read_settings(configuration: conf.ConfigRead) -> PermitSettings:
    """Read spending and guest safety limits before execution."""
    enabled = _hana_on()
    safety = hana_guest.read_settings(configuration, enabled=enabled)
    start = _read_start_settings(configuration, enabled=enabled,
                                 permit_max_seconds=safety.permit_max_seconds)
    return PermitSettings(start.enabled, start.region, start.instance_type, start.fallback_instance_types,
        start.spot_max_usd_per_hour, start.root_gib, start.data_gib, start.daily_budget_usd,
        start.gp3_usd_per_gib_month, start.permit_max_seconds, safety.guard_grace_seconds)


@dataclass(frozen=True)
class PermitIssued:
    permit: hana_guest.WorkPermit
    exposure: ledger.HanaComputeExposure


# The refusal reason of the Hana daily budget.
HANA_BUDGET_REFUSAL = 'hana_daily_budget_usd'
# The refusal reasons that save a limit notice.
_LIMIT_REFUSALS = ledger.LIMIT_REASONS | {HANA_BUDGET_REFUSAL}


@dataclass(frozen=True)
class PermitRefused:
    reason: str


@dataclass(frozen=True)
class StartReserved:
    exposure: ledger.HanaComputeExposure


@dataclass(frozen=True)
class StartAffordable:
    """A projected start fits the current limits without reserving spending."""
    expires_at: int


@dataclass(frozen=True)
class StorageReserved:
    exposure: ledger.HanaStorageExposure


@dataclass(frozen=True)
class _PreviewFileVersion:
    stamp: conf.ConfigurationStamp
    size: int


@dataclass(frozen=True)
class _PreviewFileAbsent:
    """The file does not exist when the preview checks its inputs."""


@dataclass(frozen=True)
class _PreviewLedgerVersion:
    file: _PreviewFileVersion = field(compare=False)
    spending: bytes


type _PreviewInputs = dict[Path, _PreviewFileVersion | _PreviewFileAbsent | _PreviewLedgerVersion]
_REPOSITORY_GATE_CONFIG = Path(__file__).resolve().parents[2] / 'config/cloud_gate.conf'


def _setup_record_path(book: ledger.CostLedger) -> Path:
    return book.directory / 'hana' / 'setup.json'


def _preview_inputs(book: ledger.CostLedger, account: Path, workload: Path, lifecycle: Path,
                    previous: _PreviewInputs) -> _PreviewInputs:
    versions: _PreviewInputs = {}
    for path in (book.path, book.launch_history_path, account, workload, lifecycle, _setup_record_path(book),
                 conf.path('cloud_gate'), conf.path('build_targets'), _REPOSITORY_GATE_CONFIG, *book.bill_paths()):
        try:
            stat = path.stat()
        except FileNotFoundError:
            versions[path] = _PreviewFileAbsent()
        else:
            version = _PreviewFileVersion(conf.ConfigurationStamp.from_stat(stat), stat.st_size)
            versions[path] = version
            if path == book.path:
                saved = previous.get(path)
                if isinstance(saved, _PreviewLedgerVersion) and saved.file == version:
                    versions[path] = saved
                elif (digest := book.spending_preview_digest(version.stamp)) is not None:
                    versions[path] = _PreviewLedgerVersion(version, digest)
    return versions


@dataclass(frozen=True)
class _SharedPlacementPreview:
    inputs: _PreviewInputs
    result: StartAffordable | PermitRefused
    checked_at: float
    deadline: float
    monotonic_deadline: float


@dataclass(frozen=True)
class _NoPlacementPreview:
    """The process has no reusable decision for the Hana target."""


class _PlacementPreview:
    """Share the most recent Hana placement preview within the process."""

    def __init__(self) -> None:
        self.lock: Lock = Lock()
        self.cached: _SharedPlacementPreview | _NoPlacementPreview = _NoPlacementPreview()

    def read(self, book: ledger.CostLedger, account: Path, configuration: conf.ConfigRead, lifecycle: Path
             ) -> StartAffordable | PermitRefused:
        with self.lock:
            workload = configuration.source
            saved = self.cached
            previous = saved.inputs if isinstance(saved, _SharedPlacementPreview) else {}
            inputs = _preview_inputs(book, account, workload, lifecycle, previous)
            version = inputs[workload]
            current_workload = isinstance(version, _PreviewFileVersion) and version.stamp == configuration.stamp
            now, started = time.time(), time.monotonic()
            if (current_workload and isinstance(saved, _SharedPlacementPreview) and saved.inputs == inputs
                    and saved.checked_at <= now < saved.deadline and started < saved.monotonic_deadline):
                self.cached = replace(saved, inputs=inputs)
                return saved.result
            self.cached = _NoPlacementPreview()
            with conf.diagnostics() as configuration_warnings:
                enabled = _hana_on()
                permit = hana_guest.read_permit_window(configuration, enabled=enabled)
                settings = _read_start_settings(configuration, enabled=enabled,
                                                permit_max_seconds=permit.permit_max_seconds)
                try:
                    max_age = configuration.whole('preview_max_age_s')
                except conf.Unusable:
                    max_age = 0
                result = HanaSpending(book, account, settings).preview_start(int(now), int(now) + settings.permit_max_seconds)
            # Git recovery emits a warning and can change without a live file change.
            if current_workload and max_age > 0 and not configuration_warnings:
                current = _preview_inputs(book, account, workload, lifecycle, inputs)
                if inputs == current:
                    self.cached = _SharedPlacementPreview(current, result, now, now + max_age, started + max_age)
            return result


_placement_preview = _PlacementPreview()


def preview_placement_start(book: ledger.CostLedger, account: Path, configuration: conf.ConfigRead, lifecycle: Path
                            ) -> StartAffordable | PermitRefused:
    """Project eligibility for a stopped Hana box."""
    result = _placement_preview.read(book, account, configuration, lifecycle)
    if isinstance(result, PermitRefused) and result.reason in _LIMIT_REFUSALS:
        book.start_limit_notice_delivery(account, time.time())
    return result


class HanaSpending[Settings: StartPermitSettings]:
    """Serialize permits and lifecycle evidence with the account ledger."""

    def __init__(self, book: ledger.CostLedger, account_settings: Path, settings: Settings, *,
                 notify: Callable[[ledger.LimitEvent], bool] | None = None):
        self.book: ledger.CostLedger = book
        self.account_settings: Path = account_settings
        self.settings: Settings = settings
        self.notify: Callable[[ledger.LimitEvent], bool] | None = notify

    def _notified[Result](self, now: int, result: Result) -> Result:
        """Start delivery after the ledger lock releases."""
        if isinstance(result, PermitRefused) and result.reason in _LIMIT_REFUSALS:
            self.book.start_limit_notice_delivery(self.account_settings, now, self.notify, daemon=False)
        return result

    def _check(self, state: ledger.LedgerEvidence, now: int, *, placement_preview: bool = False
               ) -> PermitRefused | ledger.SpendingAllowed:
        assess = self.book.placement_spending_preview if placement_preview else self.book.spending_decision
        decision = assess(state, self.account_settings, now)
        if not isinstance(decision, ledger.SpendingAllowed):
            return PermitRefused(decision.reason)
        policy = decision.evidence.policy
        if isinstance(policy, ledger.SpendingPolicyUnavailable):
            return PermitRefused(policy.reason)
        daily, _monthly = ledger.spending_periods(ledger.hana_intervals(
            state, now, policy.box_minimum_seconds, reserve=True), ZoneInfo('UTC'))
        today = datetime.fromtimestamp(now, ZoneInfo('UTC')).date().isoformat()
        over = [(day, usd) for day, usd in daily.items() if day >= today and usd > self.settings.daily_budget_usd]
        if over:
            day, usd = over[0]
            ledger.record_limit_event(state, policy, ledger.HANA_DAILY_PERIOD, day, usd,
                                      self.settings.daily_budget_usd, now)
            return PermitRefused(HANA_BUDGET_REFUSAL)
        return decision

    def reserve_storage(self, now: int) -> StorageReserved | PermitRefused:
        """Reserve retained storage before provisioning the box."""
        return self._notified(now, self._reserve_storage(now))

    def _reserve_storage(self, now: int) -> StorageReserved | PermitRefused:
        if not self.settings.enabled:
            return PermitRefused('Hana is disabled')
        with self.book.transaction() as state:
            for row in state.hana_storage:
                if isinstance(row.state, ledger.HanaExposureOpen):
                    decision = self._check(state, now)
                    return decision if isinstance(decision, PermitRefused) else StorageReserved(row)
            proposed = ledger.HanaStorageExposure(now, self.settings.storage_usd_per_month)
            candidate = replace(state, hana_storage=[*state.hana_storage, proposed])
            decision = self._check(candidate, now)
            if isinstance(decision, PermitRefused):
                return decision
            state.hana_storage = candidate.hana_storage
            return StorageReserved(proposed)

    def reserve_setup(self, now: int, expires: int, *, expected_generation: int = 0,
                      before_commit: Callable[[ledger.HanaComputeExposure], None] | None = None
                      ) -> StartReserved | PermitRefused:
        """Reserve or extend setup without a permit."""
        return self._reserve_compute(now, expires, expected_generation=expected_generation, approved_setup=True,
                                     before_commit=before_commit)

    def record_setup_instance_type(self, generation: int, instance_type: str) -> None:
        """Set the machine type on the exposure for the launched instance."""
        with self.book.transaction() as state:
            state.hana_compute = [replace(row, instance_type=instance_type)
                                  if row.generation == generation else row for row in state.hana_compute]

    def close_setup(self, now: int, generation: int) -> None:
        """Close the compute reservation for this approved setup."""
        with self.book.transaction() as state:
            state.hana_compute = [replace(row, state=ledger.HanaExposureClosed(now))
                                  if row.generation == generation and isinstance(row.state, ledger.HanaExposureOpen)
                                  else row for row in state.hana_compute]

    def _provisioned_instance_type(self) -> str:
        path = _setup_record_path(self.book)
        try:
            saved = remote.read_record(path)
        except FileNotFoundError:
            return self.settings.instance_type
        if saved.get('instance') and 'instance_type' in saved:
            return ledger.text(saved, 'instance_type')
        return self.settings.instance_type

    def reserve_start(self, now: int, expires: int) -> StartReserved | PermitRefused:
        """Reserve a demand start before its boot identity exists."""
        return self._reserve_compute(now, expires, expected_generation=0)

    def preview_start(self, now: int, expires: int) -> StartAffordable | PermitRefused:
        """Check projected exposure and save any limit notice."""
        if not self.settings.enabled:
            return PermitRefused('Hana is disabled')
        if type(now) is not int or type(expires) is not int or now < 0 or not 0 < expires - now <= self.settings.permit_max_seconds:
            return PermitRefused('The permit deadline is outside its renewal window')
        with self.book.limit_notice_preview() as state:
            fence = state.hana_lifecycle_fence
            if isinstance(fence, ledger.HanaLifecycleFence) and now < fence.at:
                return PermitRefused('The permit time precedes the current lifecycle fence')
            if any(isinstance(row.state, ledger.HanaExposureOpen) for row in state.hana_compute):
                return PermitRefused('Confirm the previous stop before another start')
            candidate, _proposed = self._project_compute(state, now, expires)
            decision = self._check(candidate, now, placement_preview=True)
            return decision if isinstance(decision, PermitRefused) else StartAffordable(expires)

    def _project_compute(self, state: ledger.LedgerEvidence, now: int, expires: int
                         ) -> tuple[ledger.LedgerEvidence, ledger.HanaComputeExposure]:
        active = [row for row in state.hana_compute if isinstance(row.state, ledger.HanaExposureOpen)]
        generation = max((row.generation for row in state.hana_compute), default=0) + 1
        proposed = ledger.HanaComputeExposure(active[0].at if active else now, expires, generation,
            max(active[0].usd_per_hour, self.settings.spot_max_usd_per_hour) if active else self.settings.spot_max_usd_per_hour,
            instance_type=active[0].instance_type if active else self._provisioned_instance_type(),
            region=active[0].region if active else self.settings.region,
            observed_active=active[0].observed_active if active else False)
        compute = [row for row in state.hana_compute if isinstance(row.state, ledger.HanaExposureClosed)]
        storage = list(state.hana_storage)
        if not any(isinstance(row.state, ledger.HanaExposureOpen) for row in storage):
            storage.append(ledger.HanaStorageExposure(now, self.settings.storage_usd_per_month))
        return replace(state, hana_compute=[*compute, proposed], hana_storage=storage), proposed

    def check_start(self, now: int, generation: int) -> StartReserved | PermitRefused:
        """Recheck an existing reservation before a start or permit mutation."""
        return self._notified(now, self._check_start(now, generation))

    def _check_start(self, now: int, generation: int) -> StartReserved | PermitRefused:
        if not self.settings.enabled:
            return PermitRefused('Hana is disabled')
        with self.book.transaction() as state:
            for row in state.hana_compute:
                if row.generation == generation and isinstance(row.state, ledger.HanaExposureOpen) and now < row.expires:
                    decision = self._check(state, now)
                    return decision if isinstance(decision, PermitRefused) else StartReserved(row)
            return PermitRefused('The start reservation is expired or its generation is old')

    def bind_start(self, now: int, generation: int, boot_id: str) -> PermitIssued | PermitRefused:
        """Authorize an existing reservation after the controller verifies its boot identity."""
        if not boot_id.strip():
            return PermitRefused('The guest boot identity is missing')
        result = self.check_start(now, generation)
        if isinstance(result, PermitRefused):
            return result
        row = result.exposure
        return PermitIssued(hana_guest.WorkPermit(float(row.expires), str(generation), boot_id), row)

    def issue(self, now: int, expires: int, boot_id: str, *, expected_generation: int = 0) -> PermitIssued | PermitRefused:
        """Reserve a start or renewal before returning its increasing generation."""
        if not boot_id.strip():
            return PermitRefused('The guest boot identity is missing')
        result = self._reserve_compute(now, expires, expected_generation=expected_generation)
        if isinstance(result, PermitRefused):
            return result
        return PermitIssued(hana_guest.WorkPermit(float(expires), str(result.exposure.generation), boot_id), result.exposure)

    def _reserve_compute(self, now: int, expires: int, *, expected_generation: int, approved_setup: bool = False,
                         before_commit: Callable[[ledger.HanaComputeExposure], None] | None = None
                         ) -> StartReserved | PermitRefused:
        return self._notified(now, self._reserve_compute_locked(now, expires, expected_generation=expected_generation,
                                                                approved_setup=approved_setup, before_commit=before_commit))

    def _reserve_compute_locked(self, now: int, expires: int, *, expected_generation: int, approved_setup: bool,
                                before_commit: Callable[[ledger.HanaComputeExposure], None] | None
                                ) -> StartReserved | PermitRefused:
        if not self.settings.enabled and not approved_setup:
            return PermitRefused('Hana is disabled')
        if type(now) is not int or type(expires) is not int or now < 0 or not 0 < expires - now <= self.settings.permit_max_seconds:
            return PermitRefused('The permit deadline is outside its renewal window')
        with self.book.transaction() as state:
            fence = state.hana_lifecycle_fence
            if isinstance(fence, ledger.HanaLifecycleFence) and now < fence.at:
                return PermitRefused('The permit time precedes the current lifecycle fence')
            active = [row for row in state.hana_compute if isinstance(row.state, ledger.HanaExposureOpen)]
            if expected_generation and active and approved_setup:
                if active[0].generation != expected_generation:
                    return PermitRefused('The setup reservation generation is old')
                expires = max(active[0].expires, expires)
            elif expected_generation and not approved_setup:
                if not active or active[0].generation != expected_generation:
                    return PermitRefused('The permit generation is old')
                if now >= active[0].expires or expires <= active[0].expires:
                    return PermitRefused('The permit expired or its deadline did not increase')
            elif active:
                return PermitRefused('Confirm the previous stop before another start')
            candidate, proposed = self._project_compute(state, now, expires)
            if active and approved_setup:
                proposed = replace(proposed, generation=active[0].generation)
                candidate.hana_compute[-1] = proposed
            decision = self._check(candidate, now)
            if isinstance(decision, PermitRefused):
                return decision
            if before_commit is not None and proposed.generation != expected_generation:
                before_commit(proposed)
            state.hana_compute, state.hana_storage = candidate.hana_compute, candidate.hana_storage
            state.hana_lifecycle_fence = ledger.HanaLifecycleFence(now, proposed.generation)
            return StartReserved(proposed)

    def reconcile(self: HanaSpending[PermitSettings], now: int, observed: ledger.InstanceState, *, generation: int) -> None:
        """Apply an observation only to its generation and after the saved lifecycle time."""
        if type(now) is not int or now < 0:
            raise ValueError('The observation time must use nonnegative integer seconds')
        if type(generation) is not int or generation < 0:
            raise ValueError('The observed generation must use a nonnegative integer')
        with self.book.transaction() as state:
            current_generation = max((row.generation for row in state.hana_compute), default=0)
            if generation != current_generation:
                return
            fence = state.hana_lifecycle_fence
            active = observed in ('pending', 'running', 'stopping', 'shutting-down')
            if isinstance(fence, ledger.HanaLifecycleFence) and now <= fence.at:
                if now == fence.at and active:
                    state.hana_compute = [replace(row, observed_active=True)
                        if isinstance(row.state, ledger.HanaExposureOpen) else row for row in state.hana_compute]
                return
            latest = max((row.at for row in (*state.hana_compute, *state.hana_storage)), default=0)
            latest = max([latest, *(row.state.at for row in (*state.hana_compute, *state.hana_storage)
                                    if isinstance(row.state, ledger.HanaExposureClosed))])
            if now < latest:
                return
            if observed in ('stopped', 'terminated'):
                if isinstance(fence, ledger.HanaLifecycleUnfenced) and state.hana_compute:
                    state.hana_lifecycle_fence = ledger.HanaLifecycleFence(now, current_generation)
                    return
                state.hana_compute = [replace(row, state=ledger.HanaExposureClosed(now))
                    if isinstance(row.state, ledger.HanaExposureOpen) else row for row in state.hana_compute]
            elif active:
                state.hana_compute = [replace(row, observed_active=True)
                    if isinstance(row.state, ledger.HanaExposureOpen) else row for row in state.hana_compute]
                if not any(isinstance(row.state, ledger.HanaExposureOpen) for row in state.hana_compute):
                    current_generation += 1
                    state.hana_compute.append(ledger.HanaComputeExposure(now, now + self.settings.guard_grace_seconds,
                        current_generation, self.settings.spot_max_usd_per_hour,
                        instance_type=self._provisioned_instance_type(), region=self.settings.region, observed_active=True))
                if not any(isinstance(row.state, ledger.HanaExposureOpen) for row in state.hana_storage):
                    state.hana_storage.append(ledger.HanaStorageExposure(now, self.settings.storage_usd_per_month))
            state.hana_lifecycle_fence = ledger.HanaLifecycleFence(now, current_generation)

    def confirm_storage_deleted(self, now: int) -> None:
        """Release storage only after the controller confirms volume deletion."""
        with self.book.transaction() as state:
            if any(isinstance(row.state, ledger.HanaExposureOpen) for row in state.hana_compute):
                raise ValueError('Confirm the stop before storage deletion')
            if any(now < row.at for row in state.hana_storage):
                raise ValueError('Storage deletion precedes its creation')
            state.hana_storage = [replace(row, state=ledger.HanaExposureClosed(now))
                if isinstance(row.state, ledger.HanaExposureOpen) else row for row in state.hana_storage]
