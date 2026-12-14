"""Read AWS gate availability for the admission service child. Import only the code that this check uses."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from dataclasses import dataclass, replace
from decimal import Decimal
import json
from pathlib import Path
from threading import local
import time
from typing import Final, cast

from scripts.aws_target import ledger, run_cost
from scripts.aws_target.config import AwsOn, account_settings_path, cloud_gate_launch_switch, cloud_gate_off_reason
from scripts.aws_target.daily_limit import COUNTED_IN_DAILY_LIMIT, DailyLimitScope
from scripts.aws_target.gate_pin import NO_PIN, GatePin
from scripts.aws_target.run_cost import GateLaunchVariant as GateLaunchVariant
from scripts.build_queue import placement
from scripts.build_queue.placement import Available as Available, Unavailable as Unavailable
from scripts.build_targets import target_config
from scripts.lib import conf
from scripts.production import gate_routes
NO_GATE_RUN_TIME_VARIANT = 'Every gate variant has a recent expiry or a median box time above max_gate_minutes'


CPU_TRIAL_VCPUS: Final = {'c7a.large': 2, 'c7a.xlarge': 4}


def settings() -> conf.ConfigRead:
    return conf.read_or_repository('cloud_gate')


@dataclass(frozen=True)
class GateQuotaFit:
    known: bool
    full: bool
    recently_refused: bool


@dataclass(frozen=True)
class GateQuotaCapacity:
    quotas: dict[str, ledger.SpotQuota]
    live: dict[ledger.SpotQuotaPool, int]
    refused: frozenset[ledger.SpotQuotaPool]

    def fit(self, variant: GateLaunchVariant, values: conf.ConfigRead | None = None) -> GateQuotaFit:
        pool = ledger.SpotQuotaPool(variant.region, ledger.spot_quota_class(variant.instance_type, values))
        quota = self.quotas.get(pool.region)
        limit = quota.limit(pool.quota_class) if quota is not None else ledger.NoSpotQuota()
        vcpus = ledger.gate_vcpus(variant.instance_type, values) or CPU_TRIAL_VCPUS.get(variant.instance_type, 0)
        full = isinstance(limit, Decimal) and self.live.get(pool, 0) + vcpus > limit
        return GateQuotaFit(isinstance(limit, Decimal), full, pool in self.refused)


def gate_quota_capacity(directory: Path, snapshot: ledger.LedgerEvidence, now: float, *,
                        max_age: int, pause_seconds: int) -> GateQuotaCapacity:
    try:
        quotas = {row.region: row for row in ledger.read_spot_quotas(directory) if 0 <= now - row.read_at <= max_age}
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
        quotas = {}
    live = snapshot.live_gate_vcpus(now)
    for row in snapshot.gate_reservations:
        if (row.instance_type in CPU_TRIAL_VCPUS and isinstance(row.state, ledger.GateRunning)
                and row.region and row.expires > now and not ledger.gate_vcpus(row.instance_type)):
            pool = ledger.SpotQuotaPool(row.region, ledger.SpotQuotaClass.STANDARD)
            live[pool] = live.get(pool, 0) + CPU_TRIAL_VCPUS[row.instance_type]
    refused = frozenset(row.pool for row in snapshot.gate_quota_refusals if row.within_pause(now, pause_seconds))
    return GateQuotaCapacity(quotas, live, refused)


class _AvailabilitySpending(local):
    def __init__(self) -> None:
        self.readers: dict[Path, ledger.GateSpendingReader] = {}

    def reader(self, directory: Path) -> ledger.GateSpendingReader:
        if directory not in self.readers:
            self.readers = {directory: ledger.GateSpendingReader(directory)}
        return self.readers[directory]


_availability_spending = _AvailabilitySpending()


def availability(mode: gate_routes.SuiteMode = gate_routes.SuiteMode.GATE, daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT,
                 pin: GatePin = NO_PIN) -> Available | Unavailable | placement.EvidenceNeeded:
    """Check local deployment, capacity and spending evidence without reserving resources.

    A run outside the daily limit gets the spending answer of its own booking.
    A pinned run checks only the rows of its pin, so it waits until its own type and region have room.

    A cost file that changes during the spending check gives no answer, so the next reading reads the files again.
    """
    reader: ledger.GateSpendingReader | None = None
    try:
        values = settings()
        switch = cloud_gate_launch_switch()
        if not isinstance(switch, AwsOn):
            return Unavailable(cloud_gate_off_reason(switch))
        if refusal := pin.off_box_refusal(values):
            return Unavailable(refusal)
        directory = target_config.ssh_target_state_directory('aws')
        path = directory / 'gate-deployment.json'
        if not path.is_file():
            return Unavailable('image or stack is absent')
        policy_path = account_settings_path()
        policy = conf.read(policy_path)
        deployment = read(path)
        if 'regions' not in deployment:
            deployment = {**deployment, 'regions': [{**deployment, 'region': deployment.get('region', policy.text('region'))}]}
        regions = [{**row, 'subnets': row.get('subnets', [])} for row in ledger.rows(deployment, 'regions')
                   if row.get('image') and row.get('template')]
        variants = run_cost.deployed_gate_variants({**deployment, 'regions': regions}, pin.gate_types(values)).variants
        if not variants:
            return Unavailable('image or stack is absent for configured gate types')
        variants = tuple(variant for variant in variants if pin.admits(variant))
        if not variants:
            return Unavailable(f'No deployed gate subnet matches {pin.words()}')
        reader = _availability_spending.reader(directory)
        snapshot = reader.read_snapshot()
        checked_at = time.time()
        now = int(checked_at)
        quota_pause_seconds = values.whole('capacity_pause.maximum_seconds')
        journal = snapshot.launch_history
        timing = run_cost.read_gate_timing(journal, checked_at, policy)
        eligible = run_cost.gate_variant_eligibility(variants, timing.evidence, mode.value,
                                                    max_gate_minutes=values.whole('max_gate_minutes'))
        if not eligible.variants:
            return Unavailable(NO_GATE_RUN_TIME_VARIANT)
        quotas = gate_quota_capacity(directory, snapshot.evidence, checked_at,
                                     max_age=policy.whole('price_max_age_seconds'), pause_seconds=quota_pause_seconds)
        ready = [variant for variant in eligible.variants if (fit := quotas.fit(variant)).known
                 and not fit.full and not fit.recently_refused]
        if not ready:
            return Unavailable('No gate variant has current Spot quota room')
        placement_history = run_cost.read_placement_run_history(journal, checked_at, values, policy,
                                                                policy.text('region'))
        if all((variant.region, variant.instance_type, variant.zone) in placement_history.capacity_pauses
               or (variant.region, variant.zone) in placement_history.interrupted_zones for variant in ready):
            return Unavailable('All gate variants with Spot quota room are in a zone pause')
        proposed = replace(ledger.gate_booking(values, 'placement-preview', now, now + values.whole('lifetime_minutes') * 60),
                           daily_limit=daily_limit)
        try:
            reason = reader.availability_booking_refusal(policy_path, proposed)
        except ledger.SpendingInputsChanged:
            raise
        except (OSError, ValueError, ArithmeticError) as error:
            return Unavailable(str(error) or 'The gate booking cost is unavailable')
        return Unavailable(reason) if reason else Available()
    except ledger.SpendingInputsChanged as error:
        return placement.EvidenceNeeded(str(error))
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, RecursionError):
        return Unavailable('The local AWS gate evidence is unavailable')
    finally:
        if reader is not None:
            reader.trim_availability_launch_cache()


def read(path: Path) -> dict[str, object]:
    return ledger.mapping(cast(object, json.loads(path.read_text())))
