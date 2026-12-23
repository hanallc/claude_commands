"""Cache the AWS instance catalog for the Machines search."""

from collections.abc import Callable
from dataclasses import asdict, dataclass
from enum import StrEnum
import json
from pathlib import Path
import sys
from threading import Lock, Thread
from typing import cast
import re
from subprocess import SubprocessError
import time

from scripts.aws_target import admin_secrets, aws_target, ledger
from scripts.aws_target.aws_cli import AwsCli, AwsUnavailable, execute_command
from scripts.lib import conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.file_lock import LockAvailability, LockResult, exclusive, probe_existing_exclusive

NAME = 'instance_catalog.json'
REFRESH_SECONDS = 86400
INSTANCE_TYPE = re.compile(r'[a-z][a-z0-9-]*\.[a-z0-9][a-z0-9-]*')
REFRESH_LOCK = 'instance-catalog.lock'
_refresh_lock = Lock()
_refreshing: set[Path] = set()


class Kind(StrEnum):
    CPU = 'CPU'
    GPU = 'GPU'
    ACCELERATOR = 'Accelerator'


@dataclass(frozen=True)
class InstanceType:
    name: str
    kind: Kind
    vcpus: int
    offered_at_home: bool


@dataclass(frozen=True)
class Catalog:
    types: tuple[InstanceType, ...] = ()
    read_at: int = 0
    attempted_at: int = 0
    refresh_failed: bool = False


@dataclass(frozen=True)
class SearchCatalog:
    catalog: Catalog
    refreshing: bool


def read(directory: Path) -> Catalog:
    """Read the last usable catalog and the last refresh attempt."""
    try:
        raw = ledger.mapping(cast(object, json.loads((directory / NAME).read_text(encoding='utf-8'))))
        types = tuple(InstanceType(ledger.text(row, 'name'), Kind(ledger.text(row, 'kind')),
                                   ledger.instant(row, 'vcpus'), row.get('offered_at_home') is True)
                      for row in ledger.rows(raw, 'types'))
        return Catalog(types, ledger.instant(raw, 'read_at'), ledger.instant(raw, 'attempted_at'),
                       raw.get('refresh_failed') is True)
    except (OSError, ValueError, KeyError, TypeError, ledger.LedgerUnavailable):
        return Catalog()


def scaler_api() -> AwsCli:
    return aws_target.scaler_snapshot_api(conf.read('aws_target'), admin_secrets.credentials_file(), execute_command)


def _fetch(api: AwsCli) -> tuple[InstanceType, ...]:
    # AWS describes only the types of the region that it reads.
    regions = dict.fromkeys((api.region, *conf.read_or_repository('cloud_gate').words('spot_candidate_regions')))
    metadata = [api.in_region(region).call('describe-instance-types') for region in regions]
    offerings = api.call('describe-instance-type-offerings', '--location-type', 'region')
    if any(reply.get('NextToken') for reply in (*metadata, offerings)):
        raise AwsUnavailable('The instance catalog response is incomplete.')
    available = {ledger.text(row, 'InstanceType') for row in ledger.rows(offerings, 'InstanceTypeOfferings')}
    instances: dict[str, InstanceType] = {}
    for row in (row for reply in metadata for row in ledger.rows(reply, 'InstanceTypes')):
        name = ledger.text(row, 'InstanceType')
        vcpus = ledger.instant(ledger.mapping(row.get('VCpuInfo')), 'DefaultVCpus')
        if not INSTANCE_TYPE.fullmatch(name) or not vcpus:
            raise ValueError('AWS returned an invalid instance type.')
        kind = Kind.CPU
        if row.get('GpuInfo'):
            kind = Kind.GPU
        elif any(row.get(key) for key in ('FpgaInfo', 'InferenceAcceleratorInfo', 'NeuronInfo', 'MediaAcceleratorInfo')):
            kind = Kind.ACCELERATOR
        instances[name] = InstanceType(name, kind, vcpus, name in available)
    if not instances or not available:
        raise AwsUnavailable('AWS returned an empty instance catalog.')
    return tuple(sorted(instances.values(), key=lambda item: item.name))


def refresh(directory: Path, *, make_api: Callable[[], AwsCli] = scaler_api,
            clock: Callable[[], float] = time.time) -> Catalog:
    """Try at most once per day. Keep the previous data when AWS fails."""
    directory.mkdir(parents=True, exist_ok=True)
    with exclusive(directory / REFRESH_LOCK, wait=False) as lock:
        previous = read(directory)
        now = int(clock())
        if lock is LockResult.BUSY or previous.attempted_at and now < previous.attempted_at + REFRESH_SECONDS:
            return previous
        path = directory / NAME
        catalog = Catalog(previous.types, previous.read_at, now, refresh_failed=True)
        write_text_atomic(path, json.dumps(asdict(catalog)))
        try:
            types = _fetch(make_api())
        except (AwsUnavailable, OSError, ValueError, KeyError, TypeError, SubprocessError, ledger.LedgerUnavailable):
            return catalog
        catalog = Catalog(types, int(clock()), now)
        write_text_atomic(path, json.dumps(asdict(catalog)))
        return catalog


def _refresh_for_search(directory: Path) -> None:
    try:
        _ = refresh(directory)
    except OSError as error:
        print(f'Machines catalog refresh: {error}', file=sys.stderr)
    finally:
        with _refresh_lock:
            _refreshing.remove(directory)


def read_for_search(directory: Path, *, now: float) -> SearchCatalog:
    """Return saved results and start one background refresh when due."""
    directory = directory.resolve()
    with _refresh_lock:
        catalog = read(directory)
        if directory in _refreshing or probe_existing_exclusive(directory / REFRESH_LOCK) is LockAvailability.HELD:
            return SearchCatalog(catalog, refreshing=True)
        if catalog.attempted_at and now < catalog.attempted_at + REFRESH_SECONDS:
            return SearchCatalog(catalog, refreshing=False)
        _refreshing.add(directory)
        try:
            Thread(target=_refresh_for_search, args=(directory,), daemon=True).start()
        except RuntimeError:
            _refreshing.remove(directory)
            raise
        return SearchCatalog(catalog, refreshing=True)
