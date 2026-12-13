"""A per-run box type and region for one AWS gate run (List 931).

A pinned run launches only the pinned type in the pinned region, and it never runs on another machine.
Ranking, quota and limit checks stay; they choose only among the pinned rows.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib import import_module
from typing import TYPE_CHECKING, Protocol, cast

if TYPE_CHECKING:
    from pathlib import Path

    from scripts.lib import conf

# The gate.py flags that pin one run.
BOX_TYPE_FLAG = '--box-type'
REGION_FLAG = '--region'
# The saved keys of a pin in the cloud gate request and in each launch row.
BOX_TYPE_PIN = 'box_type_pin'
REGION_PIN = 'region_pin'


@dataclass(frozen=True)
class Unpinned:
    """The normal ranking chooses this value."""


@dataclass(frozen=True)
class Pinned:
    """The run takes only this value."""
    value: str


UNPINNED = Unpinned()
type PinValue = Unpinned | Pinned


class LaunchRow(Protocol):
    """One deployed gate launch row: a box type in a region."""

    @property
    def region(self) -> str: ...

    @property
    def instance_type(self) -> str: ...


class _DeploymentReader(Protocol):
    def read_deployed_gate_variants(self, directory: Path, types: tuple[str, ...], home: str) -> tuple[LaunchRow, ...]: ...


@dataclass(frozen=True)
class GatePin:
    """The box type and region that one run takes; an unpinned value keeps the normal ranking."""
    box_type: Pinned | Unpinned = UNPINNED
    region: Pinned | Unpinned = UNPINNED

    @property
    def pinned(self) -> bool:
        return isinstance(self.box_type, Pinned) or isinstance(self.region, Pinned)

    def admits(self, variant: LaunchRow) -> bool:
        """Keep a launch row that the pin allows."""
        return ((not isinstance(self.box_type, Pinned) or variant.instance_type == self.box_type.value)
                and (not isinstance(self.region, Pinned) or variant.region == self.region.value))

    def gate_types(self, values: conf.ConfigRead) -> tuple[str, ...]:
        """Read the gate lane types in price tie order."""
        from scripts.aws_target.config import gate_spot_policy

        return gate_spot_policy(values).types

    def off_box_refusal(self, values: conf.ConfigRead) -> str | None:
        """Give the reason when the pinned type is off."""
        from scripts.aws_target import machines

        if isinstance(self.box_type, Pinned):
            machine = machines.spec(self.box_type.value, values)
            if machine is not None and not machine.enabled:
                return f'{BOX_TYPE_FLAG} {self.box_type.value} is off in cloud_gate.conf'
        return None

    def words(self) -> str:
        """Give the gate.py flags of the pin, for a reason."""
        return ' '.join(f'{flag} {value.value}' for flag, value in ((BOX_TYPE_FLAG, self.box_type), (REGION_FLAG, self.region))
                        if isinstance(value, Pinned))

    def fields(self) -> dict[str, str]:
        """Give the saved fields of the pin; an unpinned value has no field."""
        return {key: value.value for key, value in ((BOX_TYPE_PIN, self.box_type), (REGION_PIN, self.region))
                if isinstance(value, Pinned)}


NO_PIN = GatePin()


def _pin_value(text: str) -> PinValue:
    value = text.strip()
    return Pinned(value) if value else UNPINNED


def _flag_value(command: Sequence[str], flag: str) -> PinValue:
    for index, word in enumerate(command):
        if word == flag and index + 1 < len(command):
            return _pin_value(command[index + 1])
        if word.startswith(flag + '='):
            return _pin_value(word.removeprefix(flag + '='))
    return UNPINNED


def gate_pin(box_type: str, region: str) -> GatePin:
    """Read the pin from the gate.py flag values; an empty value keeps the normal ranking."""
    return GatePin(_pin_value(box_type), _pin_value(region))


def command_pin(command: Sequence[str]) -> GatePin:
    """Read the pin of a run from its gate command words."""
    return GatePin(_flag_value(command, BOX_TYPE_FLAG), _flag_value(command, REGION_FLAG))


def saved_pin(record: Mapping[str, object]) -> GatePin:
    """Read the pin from the saved fields of a cloud gate request."""
    return gate_pin(str(record.get(BOX_TYPE_PIN, '')), str(record.get(REGION_PIN, '')))


def pin_refusal(pin: GatePin, deployed: Sequence[LaunchRow], regions: Sequence[str]) -> str | None:
    """Give the reason a pin can never launch, or None for a pin that a deployed row allows."""
    if isinstance(pin.region, Pinned) and pin.region.value not in regions:
        return f'{REGION_FLAG} {pin.region.value} is not in the cloud_gate regions ({", ".join(regions)})'
    types = tuple(dict.fromkeys(variant.instance_type for variant in deployed))
    if isinstance(pin.box_type, Pinned) and pin.box_type.value not in types:
        return f'{BOX_TYPE_FLAG} {pin.box_type.value} is not a deployed gate type ({", ".join(types) or "none"})'
    if not any(pin.admits(variant) for variant in deployed):
        return f'No deployed gate subnet matches {pin.words()}'
    return None


def read_pin_refusal(pin: GatePin) -> str | None:
    """Check a pin against the configured regions and the local deployment before the run waits."""
    from scripts.aws_target.config import account_settings_path, gate_regions
    from scripts.build_targets import target_config
    from scripts.lib import conf

    if not pin.pinned:
        return None
    try:
        home = conf.read(account_settings_path()).text('region')
        regions = gate_regions(home)
        values = conf.read_or_repository('cloud_gate')
        if refusal := pin.off_box_refusal(values):
            return refusal
        types = pin.gate_types(values)
    except (OSError, ValueError, conf.Unusable) as error:
        return f'The gate cannot check {pin.words()}: {error}'
    if isinstance(pin.box_type, Pinned) and pin.box_type.value not in types:
        return f'{BOX_TYPE_FLAG} {pin.box_type.value} is not a configured gate type ({", ".join(types) or "none"})'
    # run_cost reaches placement through the ledger notices, and placement imports this module, so a static import makes a cycle.
    run_cost = cast(_DeploymentReader, cast(object, import_module('scripts.aws_target.run_cost')))
    deployed = run_cost.read_deployed_gate_variants(target_config.ssh_target_state_directory('aws'), types, home)
    return pin_refusal(pin, deployed, regions)
