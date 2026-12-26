"""Require live, validated settings before permitting AWS spending."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypeVar, cast
from collections.abc import Callable
import json
from zoneinfo import ZoneInfo

from scripts.aws_target import machines
from scripts.lib import conf
from scripts.build_targets import target_config
if TYPE_CHECKING:
    from scripts.lib import build_folders
    from scripts.production import staff


def gpu_trial_root() -> Path:
    """Return the folder for GPU trials and the sources of old trials."""
    return Path.home() / ".local/state/gpu-size-trial"


def gpu_trial_build_folder() -> Path:
    """Return the build folder that holds the exported sources of GPU trials."""
    from scripts.lib import build_folders  # Most readers of this module need no build folder.

    return build_folders.unit_folder("claude", ".aws")


def gpu_trial_target(name: str) -> build_folders.BuildFolderSpec:
    from scripts.lib import build_folders

    return build_folders.BuildFolderSpec(kind="target", parent=gpu_trial_build_folder(),
                                        purpose=name, suffix_length=0)


@dataclass(frozen=True)
class AwsOn:
    """At least one named target has an on switch."""


@dataclass(frozen=True)
class AwsOff:
    """A named target has an off switch."""


@dataclass(frozen=True)
class AwsSwitchUnusable:
    """No named machine is on, and the enabled value of one is not usable, which counts as off."""
    reason: str


type AwsSwitch = AwsOn | AwsOff | AwsSwitchUnusable


@dataclass(frozen=True)
class CloudGateDisabled(AwsOff):
    """A switch or a zero lane prevents new cloud gates."""
    setting: str


@dataclass(frozen=True)
class CloudGateLaneMissing(AwsSwitchUnusable):
    """The live registry has no lane for cloud gates."""
    key: str


type CloudGateSwitch = AwsOn | CloudGateDisabled | AwsSwitchUnusable


def aws_switch(*targets: str) -> AwsSwitch:
    """Check the current switch of each named AWS target."""
    registry = conf.read("build_targets")
    unusable: list[str] = []
    for target in targets:
        try:
            if target_config.target_enabled(registry, target):
                return AwsOn()
        except conf.Unusable as error:
            unusable.append(str(error))
    return AwsSwitchUnusable('; '.join(unusable)) if unusable else AwsOff()


def cloud_gate_launch_switch(registry: conf.ConfigRead | None = None,
                             target: str = 'claude-aws') -> CloudGateSwitch:
    """Check whether the switch and lane permit new cloud gates."""
    registry = conf.read('build_targets') if registry is None else registry
    repository = 'claude_commands'
    lane_key = target_config.lane_key(target, repository)
    try:
        if not target_config.target_enabled(registry, target, missing=conf.UseConfiguredValue.CURRENT):
            key = registry.effective_key(f'enabled.{target}')
            return CloudGateDisabled(f'{key}=off')
    except conf.Unusable as error:
        return AwsSwitchUnusable(str(error))
    try:
        limit = target_config.lane_limit(registry, target, repository, required=True)
        if isinstance(limit, target_config.ClosedLane):
            return CloudGateDisabled(f'{registry.effective_key(lane_key)}=0')
        _ = lane_spot_limits(registry, f'{target}.{repository}')
    except conf.Unusable as error:
        if target_config.lane_key_is_missing(registry, lane_key):
            return CloudGateLaneMissing(str(error), lane_key)
        return AwsSwitchUnusable(str(error))
    return AwsOn()


def cloud_gate_off_reason(switch: AwsOff | AwsSwitchUnusable) -> str:
    """Name why the cloud gate routes make no AWS call."""
    return switch.reason if isinstance(switch, AwsSwitchUnusable) else target_config.CLOUD_GATE_OFF_REASON


def gate_regions(home: str, configuration: conf.ConfigRead | None = None) -> tuple[str, ...]:
    """Read the ordered regions permitted by the account policy."""
    values = configuration if configuration is not None else conf.read_or_repository('cloud_gate')
    regions = tuple(values.words('regions'))
    if not regions or regions[0] != home or len(set(regions)) != len(regions):
        raise ValueError('regions must start with the home region and contain no duplicates')
    return regions


@dataclass(frozen=True)
class SpotPolicy:
    types: tuple[str, ...]
    cap: Decimal


def lane_spot_limits(registry: conf.ConfigRead, lane: str) -> tuple[machines.MachineKind, Decimal]:
    """Read the required kind and hourly cap from the target registry."""
    kind = registry.value(f'needs.{lane}', machines.machine_kind, recover_invalid=False)
    cap = registry.value(f'cap.{lane}', machines.spot_cap, recover_invalid=False)
    return kind, cap


def lane_spot_policy(lane: str, values: conf.ConfigRead) -> SpotPolicy:
    """Read the types and hourly cap of a lane."""
    kind, cap = lane_spot_limits(conf.read_or_repository('build_targets'), lane)
    return SpotPolicy(machines.listed(kind, values), cap)


def gate_spot_policy(values: conf.ConfigRead) -> SpotPolicy:
    return lane_spot_policy('claude-aws.claude_commands', values)


def trial_spot_policy(values: conf.ConfigRead) -> SpotPolicy:
    cap = values.value('cap.trial', machines.spot_cap, recover_invalid=False)
    return SpotPolicy(machines.listed('gpu', values, list_name='test_machines'), cap)


def default_gate_types(values: conf.ConfigRead) -> tuple[str, ...]:
    """Read the CPU types for gate history and page reports."""
    return machines.listed('cpu', values)


def gate_deployment(path: Path, home: str) -> dict[str, object]:
    """Migrate the single-region record once and read the regional form."""
    from scripts.lib.atomic_file import write_text_atomic
    value = cast(dict[str, object], json.loads(path.read_text()))
    if 'regions' not in value:
        regional = {key: value.pop(key) for key in ('image', 'subnets', 'template', 'version', 'security_group') if key in value}
        regional['region'] = value.pop('region', home)
        value['regions'] = [regional]
        write_text_atomic(path, json.dumps(value, sort_keys=True) + '\n')
    return value


def account_settings_path() -> Path:
    """Use the installed account settings regardless of the checkout's CONF_DIR."""
    return Path.home() / '.claude/config/aws_target.conf'


@dataclass(frozen=True)
class MeasurementUnavailable:
    reason: str


@dataclass(frozen=True)
class LimitSettingEvidence:
    key: str
    origin: Literal["live", "recovered", "unavailable"]
    reason: str


class SpendingConfigurationUnavailable(ValueError):
    def __init__(self, reason: str, limits: tuple[LimitSettingEvidence, ...]) -> None:
        super().__init__(reason)
        self.limits: tuple[LimitSettingEvidence, ...] = limits


@dataclass(frozen=True)
class SpendingSettings:
    daily_limit_usd: Decimal
    monthly_limit_usd: Decimal
    fallback_usd_per_hour: Decimal
    fixed_usd_per_month: Decimal
    fixed_components: tuple[tuple[str, Decimal], ...]
    accounting_zone: ZoneInfo
    price_refresh_seconds: int
    price_max_age_seconds: int
    observation_max_age_seconds: int
    cost_explorer_interval_seconds: int
    cost_explorer_read_usd: Decimal
    cost_explorer_lookback_days: int
    cost_explorer_watch_days: int
    cost_explorer_unchanged_reads: int
    cost_explorer_change_recipient: staff.Duty
    notification_recipient: staff.Duty
    notification_timeout_s: int
    notification_retry_s: int
    cost_explorer_tag_key: str
    cost_explorer_tag_value: str
    limits: tuple[LimitSettingEvidence, ...]
    box_minimum_seconds: int
    instance_type: str
    spot_max_usd_per_hour: Decimal
    cost_explorer_daily_limit: int


def money(value: str) -> Decimal:
    amount = conf.decimal(value)
    if amount < 0:
        raise ValueError("expected finite nonnegative money")
    return amount


def positive_seconds(value: str) -> int:
    seconds = int(value)
    if seconds <= 0:
        raise ValueError("expected positive whole seconds")
    return seconds


T = TypeVar('T')


def _live(settings: conf.ConfigRead, key: str, convert: Callable[[str], T]) -> T:
    result = settings.origin(key, convert)
    if not isinstance(result, conf.UsableLiveValue):
        raise ValueError(f'{key}: {result.reason}; live input is unavailable')
    return result.value


def read_settings(path: Path | conf.ConfigRead) -> SpendingSettings:
    """Refuse recovered spending data while preserving ordinary configuration recovery."""
    settings = conf.read(path) if isinstance(path, Path) else path
    limits: list[LimitSettingEvidence] = []
    errors: list[str] = []

    def amount(key: str) -> Decimal:
        origin = settings.origin(key, money)
        state = "live" if isinstance(origin, conf.UsableLiveValue) else "recovered" if isinstance(origin, conf.RecoveredValue) else "unavailable"
        reason = "" if isinstance(origin, conf.UsableLiveValue) else origin.reason
        if key in ("daily_limit_usd", "monthly_limit_usd"):
            limits.append(LimitSettingEvidence(key, state, reason))
        if not isinstance(origin, conf.UsableLiveValue):
            errors.append(f"{key}: {reason}; live spending permission is unavailable")
            return Decimal(0)
        return origin.value

    daily = amount("daily_limit_usd")
    monthly = amount("monthly_limit_usd")
    fallback = amount("fallback_usd_per_hour")
    fixed = amount("fixed_usd_per_month")
    components = tuple((key, amount(key)) for key in (
        "retained_storage_usd_per_month", "root_storage_usd_per_month", "ipv4_usd_per_month",
        "gp3_iops_usd_per_month", "gp3_throughput_usd_per_month"))
    explorer = amount("cost_explorer_read_usd")
    spot_bid = amount('spot_max_usd_per_hour')
    if errors:
        raise SpendingConfigurationUnavailable("; ".join(errors), tuple(limits))

    def live_text(key: str) -> str:
        try:
            return _live(settings, key, str)
        except ValueError as error:
            raise SpendingConfigurationUnavailable(str(error), tuple(limits)) from error

    def seconds(key: str) -> int:
        try:
            return _live(settings, key, positive_seconds)
        except ValueError as error:
            raise SpendingConfigurationUnavailable(str(error), tuple(limits)) from error

    if live_text("limit_action") != "drain":
        raise SpendingConfigurationUnavailable("limit_action: expected drain", tuple(limits))
    try:
        zone = ZoneInfo(live_text("accounting_zone"))
    except (ValueError, KeyError) as error:
        raise SpendingConfigurationUnavailable(f"accounting_zone: {error}", tuple(limits)) from error
    try:
        unchanged_reads = _live(settings, 'cost_explorer_unchanged_reads', conf.positive_whole)
        daily_reads = _live(settings, 'paid_calls.cost_explorer.daily_limit', conf.positive_whole)
    except ValueError as error:
        raise SpendingConfigurationUnavailable(str(error), tuple(limits)) from error
    lookback_days = seconds('cost_explorer_lookback_days')
    watch_days = seconds('cost_explorer_watch_days')
    if watch_days < lookback_days:
        raise SpendingConfigurationUnavailable(
            'cost_explorer_watch_days must be at least cost_explorer_lookback_days', tuple(limits))
    from scripts.production import duty_alert
    try:
        cost_duty = duty_alert.parse("cost_explorer_change_recipient", live_text("cost_explorer_change_recipient"))
        notice_duty = duty_alert.parse("notification_recipient", live_text("notification_recipient"))
    except conf.Unusable as error:
        raise SpendingConfigurationUnavailable(str(error), tuple(limits)) from error
    return SpendingSettings(daily, monthly, fallback, max(fixed, sum((cost for _, cost in components), Decimal(0))),
                            components, zone, seconds("price_refresh_seconds"), seconds("price_max_age_seconds"),
                            seconds("observation_max_age_seconds"), seconds("cost_explorer_interval_seconds"),
                            explorer, lookback_days, watch_days, unchanged_reads, cost_duty,
                            notice_duty, seconds("notification_timeout_s"),
                            seconds("notification_retry_s"), live_text("cost_explorer_tag_key"),
                            live_text("cost_explorer_tag_value"), tuple(limits), seconds('box_minimum_seconds'),
                            live_text('instance_type'), spot_bid, daily_reads)


def deployment_record(directory: Path | None = None) -> dict[str, object]:
    """Read saved resource identities without changing deployment state."""
    if directory is None:
        directory = target_config.ssh_target_state_directory('aws')
    try:
        value = cast(object, json.loads((directory / 'deployment.json').read_text()))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError('deployment.json: expected a deployment record')
    return cast(dict[str, object], value)


def deployment_outputs(directory: Path | None = None) -> dict[str, str]:
    value = deployment_record(directory).get('outputs', {})
    if not isinstance(value, dict):
        raise ValueError('deployment.json: expected text resource identities')
    entries = cast(dict[object, object], value)
    if any(not isinstance(key, str) or not isinstance(item, str) for key, item in entries.items()):
        raise ValueError('deployment.json: expected text resource identities')
    return cast(dict[str, str], value)


@dataclass(frozen=True)
class BudgetNotificationAddress:
    value: str = field(repr=False)


def read_budget_notification_address(path: Path) -> BudgetNotificationAddress:
    """Read the Budget address from a private file outside the public repository."""
    key = 'notification_email_file'
    address_path = Path(_live(conf.read(path), key, str)).expanduser()
    try:
        address_path = address_path.resolve()
        if address_path.is_relative_to(Path(__file__).resolve().parents[2]):
            raise ValueError(f'{key}: {address_path}: the address file must stay outside the public repository')
        address = address_path.read_text(encoding='utf-8').strip()
    except (OSError, UnicodeError, RuntimeError):
        raise ValueError(f'{key}: {address_path}: cannot read the private address file') from None
    if not address or '@' not in address or any(character.isspace() for character in address):
        raise ValueError(f'{key}: {address_path}: expected one address without internal whitespace')
    return BudgetNotificationAddress(address)


@dataclass(frozen=True)
class DeploymentSettings:
    region: str
    profile: str
    stack_name: str
    ami_id: str
    ami_owner_id: str
    nixos_release: str
    availability_zone: str
    vpc_id: str
    subnet_id: str
    root_device_name: str
    notice_low: int
    notice_high: int
    stop_percent: int
    timeout_s: int
    preflight_max_age_s: int
    scaler_user_name: str


def read_deployment_settings(path: Path) -> DeploymentSettings:
    """Require current deployment inputs before preparing any resource request."""
    settings = conf.read(path)
    def text(key: str) -> str:
        return _live(settings, key, str)

    def whole(key: str) -> int:
        return _live(settings, key, positive_seconds)

    region = text('region')
    zone = text('availability_zone')
    if region not in ('us-east-1', 'us-east-2') or not zone.startswith(region):
        raise ValueError('select a supported region and its availability zone')
    owner = text('ami_owner_id')
    if len(owner) != 12 or not owner.isdecimal():
        raise ValueError('ami_owner_id: expected a twelve-digit account ID')
    low, high, stop = (whole(key) for key in (
        'budget_notice_low_percent', 'budget_notice_high_percent', 'budget_stop_percent'))
    if not 0 < low < high < stop:
        raise ValueError('Budget thresholds must increase')
    return DeploymentSettings(region, text('deployment_profile'), text('stack_name'),
                              text('ami_id'), owner, text('nixos_release'), zone, text('vpc_id'), text('subnet_id'),
                              text('root_device_name'), low, high, stop,
                              whole('deployment_timeout_s'), whole('preflight_max_age_s'), text('scaler_user_name'))
