"""Map each control of the "Machines and work" table to the keys of the build settings."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from scripts.aws_target import machines as aws_machines
from scripts.build_queue import limits_view
from scripts.build_queue.limits_view import LocalRole
from scripts.build_targets import target_config
from scripts.lib import conf
from scripts.review_links import console_tune
from scripts.review_links.console_tune import SettingChange

REGISTRY = limits_view.LANE_SETTINGS_DOCUMENT
GPU_TESTS = '.gpu_tests'
GPU_TARGETS = 'gpu_test_targets'
LINUX_REPOSITORY = 'claude_commands'
AWS = 'aws'
TRIAL = 'trial'
NO_SETTING = 'This Machines setting is unavailable.'


class Kind(StrEnum):
    LINUX = 'linux'
    RUST = 'rust'
    GPU = 'gpu'

    @property
    def label(self) -> str:
        return 'GPU' if self is Kind.GPU else self.capitalize()


class Place(StrEnum):
    HOME = 'home'
    MAC = 'native'
    AWS = 'aws'


@dataclass(frozen=True)
class Row:
    """One machine of the table, with the setting keys of each kind of work."""

    name: str
    label: str
    place: Place
    targets: tuple[str, ...]
    keys: Mapping[Kind, tuple[str, ...]]
    guest: str = ''


def kind_of(key: str) -> Kind:
    """Find the kind of work of a lane or cap key: <group>.<target>.<repository>."""
    repository = key.split('.', 2)[2]
    if repository.endswith(GPU_TESTS):
        return Kind.GPU
    return Kind.LINUX if repository == LINUX_REPOSITORY else Kind.RUST


def _by_kind(keys: Iterable[str]) -> dict[Kind, tuple[str, ...]]:
    ordered = tuple(keys)
    return {kind: tuple(key for key in ordered if kind_of(key) is kind) for kind in Kind}


def rows(registry: conf.ConfigRead) -> tuple[Row, ...]:
    """List the home machine, each native Mac and AWS."""
    targets = target_config.read_targets(configuration=registry, purpose=target_config.RegistryRead.PLACEMENT)
    by_role = {role: [target for target in targets if limits_view.local_role(target) is role] for role in LocalRole}
    macs = by_role[LocalRole.NATIVE]
    guests = {_mac_of(guest, macs): guest.name for guest in by_role[LocalRole.GUEST]}
    uses = console_tune.aws_uses(registry)
    return (*(Row(home.name, home.name, Place.HOME, (home.name,), _by_kind(limits_view.lane_keys(registry, home.name)))
              for home in by_role[LocalRole.HOME]),
            *(_mac_row(registry, mac.name, guests.get(mac.name, '')) for mac in macs),
            Row(AWS, 'AWS', Place.AWS, tuple(dict.fromkeys(use.partition('.')[0] for use in uses)),
                _by_kind(f'lanes.{use}' for use in uses)))


def _mac_row(registry: conf.ConfigRead, mac: str, guest: str) -> Row:
    keys = {Kind.LINUX: _by_kind(limits_view.lane_keys(registry, guest))[Kind.LINUX] if guest else (),
            # The claude_commands lane of a Mac is work that needs a Mac. It has no kind.
            Kind.RUST: _by_kind(limits_view.lane_keys(registry, mac))[Kind.RUST],
            Kind.GPU: (GPU_TARGETS,) if GPU_TARGETS in registry.keys() else ()}
    label = registry.value(f'label.{mac}', str, default=mac.capitalize(), recover_invalid=False)
    return Row(mac, label, Place.MAC, (mac,), keys, guest)


def _mac_of(guest: target_config.Target, macs: Sequence[target_config.Target]) -> str:
    """Find the Mac that runs the guest: the first SSH hop of the guest is the host of the Mac."""
    if len(macs) == 1:
        return macs[0].name
    hop = _ssh_setting(guest, 'ssh.hops').partition(' ')[0]
    return next((mac.name for mac in macs if hop and _ssh_setting(mac, 'host') == hop), '')


def _ssh_setting(target: target_config.Target, key: str) -> str:
    if isinstance(target, target_config.LocalTarget):
        return ''
    try:
        return conf.read(target.settings).value(key, str, default='', recover_invalid=False)
    except conf.Unusable:
        return ''


def lane(registry: conf.ConfigRead, key: str) -> int:
    return int(registry.value(key, limits_view.editable_lane_count, default='0', recover_invalid=False))


def gpu_targets(registry: conf.ConfigRead) -> list[str]:
    return registry.value(GPU_TARGETS, str, default='', allow_blank=True, recover_invalid=False).split()


def switched_on(registry: conf.ConfigRead, row: Row) -> bool:
    return any(target_config.target_enabled(registry, target) for target in row.targets)


def count(registry: conf.ConfigRead, row: Row, kind: Kind) -> int:
    """Give the count of runs that the table shows."""
    keys = row.keys[kind]
    match row.place, kind:
        case Place.MAC, Kind.GPU:
            return int(row.name in gpu_targets(registry) and lane(registry, _hana_lane_key(row)) > 0)
        case Place.MAC, Kind.LINUX if switched_on(registry, row) and not target_config.target_enabled(registry, row.guest):
            return 0
        case Place.AWS, Kind.GPU:
            # Each GPU run also uses the lane of its repository.
            return max((min(lane(registry, key), lane(registry, key.removesuffix(GPU_TESTS))) for key in keys), default=0)
        case _:
            return max((lane(registry, key) for key in keys), default=0)


def setting_count(registry: conf.ConfigRead, row: Row, kind: Kind) -> int:
    """Give the count in the settings. The Rust count can make the shown GPU count lower."""
    if kind is not Kind.GPU:
        return count(registry, row, kind)
    if row.place is Place.MAC:
        return int(row.name in gpu_targets(registry))
    return max((lane(registry, key) for key in row.keys[kind]), default=0)


def _hana_lane_key(row: Row) -> str:
    """Name the lane that each GPU run on a Mac also uses."""
    return target_config.lane_key(row.name, 'hana')


def cap_keys(registry: conf.ConfigRead, name: str) -> tuple[str, ...]:
    """Find the AWS price caps of a kind, or the trial cap."""
    if name == TRIAL:
        return (f'cap.{TRIAL}',)
    return tuple(key for use in console_tune.aws_uses(registry) if kind_of(key := f'cap.{use}') == name)


def shown_cap(cap: Decimal) -> Decimal:
    """Show two decimal places unless the cap needs more."""
    return Decimal(format(cap, '.2f')) if cap == round(cap, 2) else cap


def highest_cap(config: conf.ConfigRead, keys: tuple[str, ...]) -> Decimal:
    return shown_cap(max(config.value(key, aws_machines.spot_cap, recover_invalid=False) for key in keys))


def document_of(control: str) -> str:
    """Name the settings file that holds all keys of a control."""
    return 'cloud_gate' if control == f'cap.{TRIAL}' else REGISTRY


def _config_of(registry: conf.ConfigRead, control: str) -> conf.ConfigRead:
    document = document_of(control)
    return registry if document == REGISTRY else conf.read(document)


def _stored(config: conf.ConfigRead) -> dict[str, conf.Setting]:
    return config.settings if isinstance(config.settings, dict) else {}


def _row(registry: conf.ConfigRead, name: str) -> Row:
    row = next((row for row in rows(registry) if row.name == name), None)
    if row is None:
        raise ValueError(NO_SETTING)
    return row


def _work(registry: conf.ConfigRead, setting: str) -> tuple[Row, Kind]:
    name, _, kind = setting.rpartition('.')
    row = _row(registry, name)
    if kind not in Kind or not row.keys[Kind(kind)]:
        raise ValueError(NO_SETTING)
    return row, Kind(kind)


def shown(registry: conf.ConfigRead, control: str) -> str:
    """Give the live value that the page shows for a control."""
    action, _, setting = control.partition('.')
    match action:
        case 'work':
            return str(count(registry, *_work(registry, setting)))
        case 'switch':
            return 'on' if switched_on(registry, _row(registry, setting)) else 'off'
        case 'cap' if keys := cap_keys(registry, setting):
            return f'{highest_cap(_config_of(registry, control), keys):f}'
        case _:
            raise ValueError(NO_SETTING)


def setting_value(registry: conf.ConfigRead, control: str) -> str:
    """Give the value in the settings that a save of a control compares."""
    action, _, setting = control.partition('.')
    return str(setting_count(registry, *_work(registry, setting))) if action == 'work' else shown(registry, control)


def read_value(control: str, value: str) -> str:
    """Check the form of a new value and give its stored spelling."""
    if control.startswith('switch.'):
        return limits_view.switch_value(value)
    if control.startswith('work.'):
        return limits_view.editable_lane_count(value)
    if len(value) > 64 or not console_tune.DECIMAL_VALUE.fullmatch(value):
        raise ValueError('Enter a decimal price cap.')
    return f'{conf.decimal(value):f}'


def selected_keys(registry: conf.ConfigRead, row: Row, kind: Kind) -> tuple[str, ...]:
    """Select the lanes that a new count applies to: each lane that is not 0, or all lanes when all are 0."""
    return tuple(key for key in row.keys[kind] if lane(registry, key)) or row.keys[kind]


def repositories(registry: conf.ConfigRead, row: Row, kind: Kind) -> str:
    """Name the repositories that a new count applies to."""
    names = [key.split('.', 2)[2] for key in selected_keys(registry, row, kind)]
    return ' and '.join(filter(None, (', '.join(names[:-1]), names[-1])))


def changes(registry: conf.ConfigRead, control: str, value: str) -> tuple[SettingChange, ...]:
    """List the keys that give a control its new value, in the order of the file."""
    action, _, setting = control.partition('.')
    match action:
        case 'work':
            row, kind = _work(registry, setting)
            wanted = _work_values(registry, row, kind, int(value))
        case 'switch':
            row = _row(registry, setting)
            wanted = {f'enabled.{target}': value for target in (*row.targets, row.guest) if target}
            if value == 'off' and (guest_lanes := row.keys[Kind.LINUX]) and row.guest:
                # Keep the displayed count of the guest.
                wanted |= dict.fromkeys(guest_lanes, str(count(registry, row, Kind.LINUX)))
        case 'cap' if keys := cap_keys(registry, setting):
            wanted = dict.fromkeys(keys, value)
        case _:
            raise ValueError(NO_SETTING)
    config = _config_of(registry, control)
    stored = _stored(config)
    return _changed(config, dict(sorted(wanted.items(), key=lambda item: stored[item[0]].line if item[0] in stored else -1)))


def _work_values(registry: conf.ConfigRead, row: Row, kind: Kind, new: int) -> dict[str, str]:
    if row.place is Place.MAC and kind is Kind.GPU:
        return {GPU_TARGETS: _gpu_target_value(registry, row, new)} | _raised_lanes(registry, row, (_hana_lane_key(row),), new)
    values = dict.fromkeys(selected_keys(registry, row, kind), str(new))
    if row.place is Place.AWS and kind is Kind.GPU:
        return values | _raised_lanes(registry, row, [key.removesuffix(GPU_TESTS) for key in values], new)
    if row.guest and kind is Kind.LINUX and new and switched_on(registry, row):
        values[f'enabled.{row.guest}'] = 'on'
    return values


def _raised_lanes(registry: conf.ConfigRead, row: Row, lanes: Iterable[str], new: int) -> dict[str, str]:
    """Raise each repository lane that is too low for a new GPU count. The Rust count of the row is the limit."""
    if new > count(registry, row, Kind.RUST):
        raise ValueError(f'Set Rust on {row.label} to {new} first.')
    return {key: str(new) for key in lanes if lane(registry, key) < new}


def _gpu_target_value(registry: conf.ConfigRead, row: Row, new: int) -> str:
    """Add the Mac to the targets of GPU tests, or remove it."""
    if new > 1:
        raise ValueError('Enter 0 or 1.')
    names = gpu_targets(registry)
    if new and row.name not in names:
        ordered = target_config.machine_names(registry)
        names = [*(name for name in ordered if name in names or name == row.name),
                 *(name for name in names if name not in ordered)]
    elif not new:
        names = [name for name in names if name != row.name]
    if not names:
        # An empty list permits GPU tests on each machine.
        raise ValueError('Keep one machine for GPU runs.')
    return ' '.join(names)


def _changed(config: conf.ConfigRead, wanted: Mapping[str, str]) -> tuple[SettingChange, ...]:
    """List the keys whose stored value or value on this host differs from the new value.

    The save refuses a key with a host override and gives the reason.
    """
    stored = _stored(config)

    def agrees(key: str, new: str) -> bool:
        return all(console_tune.same_value(key, stored[name].value, new) for name in {key, config.effective_key(key)})

    return tuple(SettingChange(key, stored[key].value if key in stored else '', new) for key, new in wanted.items()
                 if key not in stored or not agrees(key, new))
