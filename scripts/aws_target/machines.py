"""Read the AWS machine lists and select live Spot offers."""
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum, StrEnum, auto
from functools import lru_cache
import re
from typing import Literal

from scripts.lib import conf

type MachineKind = Literal['cpu', 'gpu']
type ListName = Literal['machines', 'test_machines']


@dataclass(frozen=True)
class MachineSpec:
    kind: MachineKind
    vcpus: int
    list_name: ListName
    enabled: bool = True


@dataclass(frozen=True)
class MachineSelection:
    kind: MachineKind
    lists: frozenset[ListName]

    def matches(self, kind: MachineKind, list_name: ListName) -> bool:
        return kind == self.kind and list_name in self.lists


class DeploymentGrant(StrEnum):
    STANDARD = 'instance_types'
    GPU = 'gpu_instance_types'


class NoDeploymentGrant(Enum):
    NO_MATCH = auto()


ALL_MACHINE_LISTS: frozenset[ListName] = frozenset(('machines', 'test_machines'))
GRANT_SELECTIONS = {
    DeploymentGrant.STANDARD: MachineSelection('cpu', ALL_MACHINE_LISTS),
    DeploymentGrant.GPU: MachineSelection('gpu', frozenset(('test_machines',))),
}


def deployment_grant(kind: MachineKind, list_name: ListName) -> DeploymentGrant | NoDeploymentGrant:
    """Find the manifest field for a configured type, including a type that is off."""
    for grant, selection in GRANT_SELECTIONS.items():
        if selection.matches(kind, list_name):
            return grant
    return NoDeploymentGrant.NO_MATCH


def grant_types(grant: DeploymentGrant, values: conf.ConfigRead) -> tuple[str, ...]:
    """Return all listed types for a grant in configuration order."""
    return tuple(name for name, row in _machine_entries(values).items()
                 if deployment_grant(row.kind, row.list_name) is grant)


def machine_kind(value: str) -> MachineKind:
    if value in ('cpu', 'gpu'):
        return value
    raise ValueError('expected cpu or gpu')


def validate_machine_fields(name: str, kind: str, vcpus: str) -> tuple[MachineKind, int]:
    """Check the type name, kind, and vCPU count for a machine list."""
    if not re.fullmatch(r'[a-z0-9]+\.[a-z0-9-]+', name):
        raise ValueError(f'{name!r}: invalid instance type')
    return machine_kind(kind), conf.positive_whole(vcpus)


def spot_cap(value: str) -> Decimal:
    cap = conf.decimal(value)
    if not 0 < cap <= 10:
        raise ValueError('expected more than 0 and at most 10 USD per hour')
    return cap


@lru_cache(maxsize=32)
def _parse_list(raw: str, list_name: ListName) -> tuple[tuple[str, MachineSpec], ...]:
    if not raw.strip():
        return ()
    rows: dict[str, MachineSpec] = {}
    for entry in raw.split(','):
        fields = entry.split()
        if len(fields) not in (3, 4):
            raise ValueError(f'{entry.strip()!r}: expected type, kind, vCPUs and optional off')
        name, kind, vcpus, *mark = fields
        if mark and mark != ['off']:
            raise ValueError(f'{entry.strip()!r}: expected off as the fourth word')
        machine_kind_value, count = validate_machine_fields(name, kind, vcpus)
        if name in rows:
            raise ValueError(f'{name}: duplicate instance type')
        rows[name] = MachineSpec(machine_kind_value, count, list_name, enabled=not mark)
    return tuple(rows.items())


def _read_lists(configuration: conf.ConfigRead) -> dict[str, MachineSpec]:
    """Return configured machines in list order, including machines that are off."""
    standard = configuration.value('machines', lambda raw: _parse_list(raw, 'machines'), allow_blank=True, recover_invalid=False)
    test = configuration.value('test_machines', lambda raw: _parse_list(raw, 'test_machines'), allow_blank=True, recover_invalid=False)
    rows = dict(standard)
    for name, machine in test:
        if name in rows:
            raise conf.Unusable(f'{configuration.source}: test_machines: {name} also occurs in machines')
        rows[name] = machine
    return rows


@dataclass
class _MachineConfiguration:
    values: conf.ConfigRead
    entries: dict[str, MachineSpec] | None = None


_configuration = ContextVar[_MachineConfiguration | None]('machine_configuration', default=None)


@contextmanager
def use_configuration(configuration: conf.ConfigRead) -> Generator[None]:
    """Use one configuration read for this operation."""
    token = _configuration.set(_MachineConfiguration(configuration))
    try:
        yield
    finally:
        _configuration.reset(token)


def read_configuration() -> conf.ConfigRead:
    saved = _configuration.get()
    return saved.values if saved is not None else conf.read_or_repository('cloud_gate')


def _machine_entries(configuration: conf.ConfigRead | None) -> dict[str, MachineSpec]:
    saved = _configuration.get()
    if saved is not None and (configuration is None or configuration is saved.values):
        if saved.entries is None:
            saved.entries = _read_lists(saved.values)
        return saved.entries
    return _read_lists(configuration if configuration is not None else read_configuration())


def read_lists(configuration: conf.ConfigRead) -> dict[str, MachineSpec]:
    """Return a copy so edits cannot change the active configuration."""
    return _machine_entries(configuration).copy()


def write_list[Result](list_name: ListName, rows: tuple[tuple[str, MachineSpec], ...], *,
                       publish: Callable[[str, str, str, str], Result], user_words: str = '') -> Result:
    """Validate the ordered list and submit it to the settings journal."""
    value = ', '.join(f'{name} {row.kind} {row.vcpus}' + ('' if row.enabled else ' off') for name, row in rows)
    if _parse_list(value, list_name) != rows:
        raise ValueError(f'{list_name}: expected machines from this list')
    return publish('cloud_gate', list_name, value, user_words or f'Save {list_name}')


def spec(instance_type: str, configuration: conf.ConfigRead | None = None) -> MachineSpec | None:
    """Return the configured machine even if it is off. Return None for an unknown type."""
    return _machine_entries(configuration).get(instance_type)


def listed(kind: MachineKind, configuration: conf.ConfigRead | None = None, *,
           list_name: ListName | None = None) -> tuple[str, ...]:
    """Return enabled types of this kind in configuration order."""
    return tuple(name for name, machine in _machine_entries(configuration).items()
                 if machine.enabled and machine.kind == kind and (list_name is None or machine.list_name == list_name))


def ranked_offers[Offer](offers: Iterable[Offer], types: tuple[str, ...], cap: Decimal, *,
                         instance_type: Callable[[Offer], str], price: Callable[[Offer], Decimal]) -> list[Offer]:
    """Rank live offers within the cap. Break a price tie in list order."""
    order = {name: index for index, name in enumerate(types)}
    return sorted((offer for offer in offers if instance_type(offer) in order and 0 <= price(offer) <= cap),
                  key=lambda offer: (price(offer), order[instance_type(offer)]))
