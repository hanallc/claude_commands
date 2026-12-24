"""Show the build machine settings and handle changes from the Machines page."""

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from functools import cache
from html import escape
import json
from pathlib import Path
import sys
import time
from typing import cast
from uuid import uuid4

from scripts.aws_target import hana_placement_adapter, instance_catalog, ledger, machines as aws_machines
from scripts.build_queue import limits_view
from scripts.build_queue.limits_view import LocalRole
from scripts.build_targets import target_config
from scripts.lib import conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.file_lock import exclusive
from scripts.lib.user_zone import user_zone
from scripts.mac_test import claim_state
from scripts.production import list_exchange, list_records, record_store, staff, the_list
from scripts.review_links import change_page, console_tune, for_you, latest_save, new_item, new_item_dialog, page_frame, setting_controls

PAGE_PATH = '/machines'
PAGE = console_tune.MACHINES_PAGE
CATALOG_PATH = '/machines/catalog'
DEPLOY_ITEMS = 'deploy_items.json'
LOCK_NAME = 'machines-save.lock'
LAST_ROW = 'Switch it off instead'
REGISTRY = 'build_targets'
HANA_LANES = 'hana-gpu.hana'
GPU_TESTS = '.gpu_tests'
HANA_UNUSED = 'Hana does not use this machine'

type SaveResult = console_tune.Saved | console_tune.Refused | console_tune.SaveConflict | console_tune.SaveFailed


def page_url() -> str:
    return PAGE_PATH


class ListName(StrEnum):
    MACHINES = 'machines'
    TEST_MACHINES = 'test_machines'

    def config_key(self) -> aws_machines.ListName:
        return 'machines' if self is ListName.MACHINES else 'test_machines'

    def required_grant(self) -> aws_machines.DeploymentGrant:
        return (aws_machines.DeploymentGrant.STANDARD if self is ListName.MACHINES
                else aws_machines.DeploymentGrant.GPU)

    def mismatch(self, kind: aws_machines.MachineKind, name: str, vcpus: int) -> str:
        grant = self.required_grant()
        if aws_machines.deployment_grant(kind, self.config_key()) is grant:
            if self is ListName.TEST_MACHINES and not hana_placement_adapter.supports_hana_gpu_tests(name, vcpus):
                return 'Hana needs a supported GPU with at least 8 vCPUs.'
            return ''
        return f'{self} accepts only {aws_machines.GRANT_SELECTIONS[grant].kind.upper()} types.'


@dataclass(frozen=True)
class ListedType:
    name: str
    enabled: bool
    vcpus: int
    kind: instance_catalog.Kind


type MachineLists = Mapping[ListName, tuple[ListedType, ...]]


def read_machine_lists() -> MachineLists:
    """Read the machine lists through the shared configuration reader."""
    rows: dict[ListName, list[ListedType]] = {key: [] for key in ListName}
    for name, spec in aws_machines.read_lists(aws_machines.read_configuration()).items():
        kind = instance_catalog.Kind.CPU if spec.kind == 'cpu' else instance_catalog.Kind.GPU
        rows[ListName(spec.list_name)].append(ListedType(name, spec.enabled, spec.vcpus, kind))
    return {key: tuple(items) for key, items in rows.items()}


def write_machine_list(key: ListName, rows: tuple[ListedType, ...], user_words: str) -> SaveResult:
    """Save one machine list through the shared configuration writer."""
    list_name = key.config_key()
    entries = tuple((row.name, aws_machines.MachineSpec(
        aws_machines.machine_kind(row.kind.lower()), row.vcpus, list_name, row.enabled)) for row in rows)
    return aws_machines.write_list(list_name, entries, publish=console_tune.publish_machine_setting, user_words=user_words)


class SwitchGroup(StrEnum):
    LOCAL = 'local'
    AWS = 'aws'


def switch_id(group: SwitchGroup, name: str) -> str:
    return f'{group}.{name}'


@dataclass(frozen=True)
class SwitchSetting:
    label: str
    target: str


@dataclass(frozen=True)
class Usage:
    label: str
    kind: instance_catalog.Kind
    cap: str
    switch: str


def usages(registry: conf.ConfigRead) -> tuple[Usage, ...]:
    labels = {
        'claude-aws.claude_commands': 'Merge test runs',
        HANA_LANES: 'Hana runs with no GPU',
        HANA_LANES + GPU_TESTS: 'Hana GPU tests',
    }
    rows: list[Usage] = []
    order = tuple(labels)
    for cap in sorted(console_tune.aws_uses(registry), key=lambda name: order.index(name) if name in order else len(order)):
        target, _, repository = cap.partition('.')
        kind = instance_catalog.Kind(registry.value(f'needs.{cap}', str, default='cpu').upper())
        rows.append(Usage(labels.get(cap, repository), kind, cap, target))
    return tuple(rows)


def aws_switch_name(target: str) -> str:
    return 'merge' if target == 'claude-aws' else target


def local_switches(registry: conf.ConfigRead) -> dict[LocalRole, SwitchSetting]:
    """Find the local columns and the settings for their switches."""
    return {role: SwitchSetting(name.capitalize() if role is LocalRole.NATIVE else name, name)
            for role, name in limits_view.local_targets(registry).items()}


def local_lanes(registry: conf.ConfigRead, target: str) -> dict[str, target_config.LaneLimit]:
    return {**target_config.repository_lanes(registry, target),
            **{name + GPU_TESTS: limit for name, limit in
               target_config.repository_lanes(registry, target, gpu_tests=True).items()}}


@dataclass(frozen=True)
class SpotQuote:
    rate: Decimal
    zone: str


@dataclass(frozen=True)
class NoCurrentPrices:
    pass


@dataclass(frozen=True)
class SpotSnapshot:
    quotes: dict[str, SpotQuote]
    latest_at: int | NoCurrentPrices = NoCurrentPrices()


def state_directory() -> Path:
    return target_config.ssh_target_state_directory('aws')


def spot_snapshot(directory: Path, now: float) -> SpotSnapshot:
    """Read the current quotes and their latest time from one snapshot."""
    regions = frozenset(conf.read('cloud_gate').words('spot_candidate_regions'))
    max_age = conf.read('aws_target').whole('price_max_age_seconds')
    try:
        rows = ledger.read_spot_prices(directory)
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
        return SpotSnapshot({})
    by_zone = {(row.region, row.instance_type, row.zone): row
               for row in sorted(rows, key=lambda row: row.read_at)
               if row.region in regions and 0 <= now - row.read_at <= max_age}
    quotes: dict[str, SpotQuote] = {}
    for row in sorted(by_zone.values(), key=lambda row: (row.usd_per_hour, row.zone)):
        _ = quotes.setdefault(row.instance_type, SpotQuote(row.usd_per_hour, row.zone))
    return SpotSnapshot(quotes, max((row.read_at for row in by_zone.values()), default=NoCurrentPrices()))


def catalog_payload(directory: Path) -> dict[str, object]:
    now = time.time()
    search = instance_catalog.read_for_search(directory, now=now)
    catalog = search.catalog
    prices = spot_snapshot(directory, now).quotes
    rows: list[dict[str, object]] = []
    for item in catalog.types:
        row: dict[str, object] = {**asdict(item), 'spot': money(prices[item.name]) if item.name in prices else '-'}
        try:
            kind = check_catalog_type(item)
        except ValueError as error:
            row['add_refusal'] = str(error)
        else:
            row['list_refusals'] = {key: reason for key in ListName if (reason := key.mismatch(kind, item.name, item.vcpus))}
        rows.append(row)
    read_at = datetime.fromtimestamp(catalog.read_at, user_zone()).strftime('%Y-%m-%d %H:%M') if catalog.read_at else ''
    return {'read_at': read_at, 'refresh_failed': catalog.refresh_failed,
            'refreshing': search.refreshing, 'types': rows}


def check_catalog_type(item: instance_catalog.InstanceType) -> aws_machines.MachineKind:
    if not instance_catalog.INSTANCE_TYPE.fullmatch(item.name):
        raise ValueError('Choose an AWS instance type.')
    try:
        kind, _ = aws_machines.validate_machine_fields(item.name, item.kind.lower(), str(item.vcpus))
    except ValueError as error:
        if item.kind is instance_catalog.Kind.ACCELERATOR:
            raise ValueError('Choose a CPU or GPU instance type.') from error
        raise
    return kind


type AssignedGrants = Mapping[aws_machines.DeploymentGrant, frozenset[str]]


def assigned_grants(directory: Path) -> AssignedGrants:
    record = claim_state.read_json_object(directory / 'gate-deployment.json') or {}
    return {field: _grant_names(record.get(field)) for field in aws_machines.DeploymentGrant}


def has_grant(grants: AssignedGrants, key: ListName, row: ListedType) -> bool:
    grant = aws_machines.deployment_grant(aws_machines.machine_kind(row.kind.lower()), key.config_key())
    return isinstance(grant, aws_machines.DeploymentGrant) and row.name in grants[grant]


def _grant_names(raw: object) -> frozenset[str]:
    if not isinstance(raw, list):
        return frozenset()
    return frozenset(value for value in cast(list[object], raw) if isinstance(value, str))


@dataclass(frozen=True)
class DeployItem:
    draft: str
    number: int = 0


def deploy_items(directory: Path) -> dict[str, DeployItem]:
    rows = claim_state.read_json_object(directory / DEPLOY_ITEMS) or {}
    items: dict[str, DeployItem] = {}
    for name, row in rows.items():
        match row:
            case {'draft': str(draft), 'number': int(number)} if number >= 0:
                items[name] = DeployItem(draft, number)
            case _:
                raise ValueError('The deploy item record is invalid.')
    return items


def _save_deploy_items(directory: Path, items: Mapping[str, DeployItem]) -> None:
    write_text_atomic(directory / DEPLOY_ITEMS, json.dumps({name: asdict(item) for name, item in items.items()}))


@dataclass(frozen=True)
class TaskNumber:
    number: int


@dataclass(frozen=True)
class ProducerTask:
    producer: new_item.Recipient
    title: str


def open_tasks() -> list[list_records.ListItem]:
    def unavailable(path: Path, error: Exception) -> None:
        raise OSError(f'Cannot check for an open deploy Task in {path}.') from error

    return [row.item for row in the_list.display_list_records(include_closed=False, on_read_error=unavailable)
            if row.item.item_type is list_records.ItemType.TASK]


def _open_task(search: TaskNumber | ProducerTask) -> int:
    for item in open_tasks():
        if isinstance(search, TaskNumber):
            if item.number == search.number:
                return item.number
        elif item.producer == search.producer.id and item.title == search.title:
            return item.number
    return 0


def _file_task(address: for_you.ConsoleAddress, options: new_item.Options, producer: new_item.Recipient,
               draft: str, title: str) -> int:
    receipt = new_item.post_item(address, options, new_item.ItemType.TASK,
        new_item.PendingListDraft(draft, producer.id, new_item_dialog.PageRecipient.PRODUCER, producer.id,
                                  producer.name, list_exchange.Nate.USER),
        title)
    if receipt.status not in (200, 201):
        raise new_item.ServerUnavailable(str(receipt.fields.get('error', 'The New item route did not save the Task.')))
    number = receipt.fields.get('list_number')
    if type(number) is int and number > 0:
        return number
    identity = receipt.fields.get('id')
    if isinstance(identity, str) and identity.startswith('L') and identity[1:].isdigit():
        return int(identity[1:])
    existing = _open_task(ProducerTask(producer, title))
    if not existing:
        raise new_item.ServerUnavailable('The Task number is unavailable. Try again.')
    return existing


def ensure_deploy_task(directory: Path, name: str) -> int:
    """Keep one open Task per type. Retry an uncertain filing with its saved draft."""
    title = f'Prepare the deploy for {name}'
    items = deploy_items(directory)
    prior = items.get(name, DeployItem(''))
    if prior.number and _open_task(TaskNumber(prior.number)):
        return prior.number
    address = new_item.console_address()
    options = new_item.read_options(address)
    keeper = record_store.list_keeper_row(conf.read_or_repository('console'), staff.snapshot())
    producer = new_item.recipient_for(keeper, options)
    if isinstance(producer, new_item.Refusal):
        raise new_item.ServerUnavailable(producer.reason)
    if existing := _open_task(ProducerTask(producer, title)):
        saved = replace(prior, number=existing)
        if saved != prior:
            items[name] = saved
            _save_deploy_items(directory, items)
        return existing
    draft = prior.draft if prior.draft and not prior.number else f'r6-{uuid4().hex}'
    items[name] = DeployItem(draft)
    _save_deploy_items(directory, items)
    number = _file_task(address, options, producer, draft, title)
    items[name] = DeployItem(draft, number)
    _save_deploy_items(directory, items)
    return number


def switch_targets(registry: conf.ConfigRead) -> dict[str, str]:
    """Map each switch on the page to its target."""
    return {**{switch_id(SwitchGroup.AWS, aws_switch_name(row.switch)): row.switch for row in usages(registry)},
            **{switch_id(SwitchGroup.LOCAL, switch.target): switch.target
               for switch in local_switches(registry).values()}}


def switch_save(key: str, value: str, shown: str) -> console_tune.TuneOutcome:
    targets = switch_targets(conf.read(REGISTRY))
    if key not in targets:
        reason = 'This setting has no switch.'
        return console_tune.TuneOutcome(console_tune.Refused(reason), conf.UnavailableValue(reason))
    return console_tune.save(PAGE, f'enabled.{targets[key]}', value, shown_value=shown)


def cap_document(key: str) -> str:
    return 'cloud_gate' if key == 'trial' else REGISTRY


def cap_save(key: str, value: str) -> SaveResult:
    caps = {row.cap: row.label for row in usages(conf.read(REGISTRY))}
    caps['trial'] = 'trial'
    if key not in caps:
        return console_tune.Refused('This setting has no price cap.')
    if len(value) > 64 or not console_tune.DECIMAL_VALUE.fullmatch(value):
        return console_tune.Refused('Enter a decimal price cap.')
    number = conf.decimal(value)
    return console_tune.publish_machine_setting(cap_document(key), f'cap.{key}', f'{number:f}',
                                                f'Set the {caps[key]} cap to {number:f} USD per hour')


def removal_refusal(directory: Path, current: ListedType, lists: MachineLists) -> str:
    book = ledger.CostLedger(directory)
    if not book.path.exists():
        return ''
    kinds = {row.name: row.kind for rows in lists.values() for row in rows}
    for booking in book.read_open_gate_evidence().gate_reservations:
        if not ledger.gate_is_open(booking):
            continue
        if booking.instance_type == current.name:
            return 'A run uses this machine. Switch it off, then remove it when the run ends.'
        # A gate can try another offer of the same kind until AWS confirms the launch.
        # A size trial reserves the exact type before launch.
        if (isinstance(booking.state, ledger.GateLaunchPending) and not booking.mode
                and kinds.get(booking.instance_type, current.kind) == current.kind):
            return 'A pending run can use this machine. Try again after the launch.'
    return ''


def list_save(directory: Path, key: ListName, action: str, name: str, *,
              read_lists: Callable[[], MachineLists] = read_machine_lists,
              write_list: Callable[[ListName, tuple[ListedType, ...], str], SaveResult] = write_machine_list,
              file_task: Callable[[Path, str], int] = ensure_deploy_task) -> SaveResult:
    """Change one list and request deployment after an addition needs it."""
    if not instance_catalog.INSTANCE_TYPE.fullmatch(name):
        return console_tune.Refused('Choose an AWS instance type.')
    lists = read_lists()
    rows = lists[key]
    current = next((row for row in rows if row.name == name), None)
    grants = assigned_grants(directory)
    user_words = f'Save {key}'
    match action:
        case 'add':
            configured = current or next((row for other, items in lists.items() if other is not key
                                           for row in items if row.name == name), None)
            if configured is None:
                entry = next((row for row in instance_catalog.read(directory).types if row.name == name), None)
                if entry is None:
                    return console_tune.Refused('Choose an instance type from the search results.')
                try:
                    kind = check_catalog_type(entry)
                except ValueError as error:
                    return console_tune.Refused(str(error))
                added = ListedType(name, False, entry.vcpus, entry.kind)
            else:
                kind = aws_machines.machine_kind(configured.kind.lower())
                added = configured
            if reason := key.mismatch(kind, name, added.vcpus):
                return console_tune.Refused(reason)
            if current is None:
                if configured is not None:
                    return console_tune.Refused('This machine is already in the other list.')
                rows += (added,)
        case 'remove' if current is not None:
            if len(rows) == 1:
                return console_tune.Refused(LAST_ROW)
            if reason := removal_refusal(directory, current, lists):
                return console_tune.Refused(reason)
            rows = tuple(row for row in rows if row.name != name)
        case 'on' | 'off' if current is not None and has_grant(grants, key, current):
            if action == 'on' and (reason := key.mismatch(aws_machines.machine_kind(current.kind.lower()), name, current.vcpus)):
                return console_tune.Refused(reason)
            rows = tuple(replace(row, enabled=action == 'on') if row == current else row for row in rows)
            user_words = f'Switch {name} {action}'
        case _:
            return console_tune.Refused('The machine or its switch is unavailable.')
    if action != 'add' or current is None:
        saved = write_list(key, rows, user_words)
        if not isinstance(saved, console_tune.Saved):
            return saved
    if action == 'add' and name not in grants[key.required_grant()]:
        try:
            _ = file_task(directory, name)
        except (OSError, ValueError, new_item.ServerUnavailable) as error:
            print(f'review-links Machines deploy Task for {name}: {error}', file=sys.stderr)
            return console_tune.SaveFailed(f'{name} was added. Refresh Machines and select File task next to {name}.')
    return console_tune.Saved()


def save(key: str, value: str, directory: Path) -> SaveResult:
    """Apply one action through the shared console tune route."""
    action, _, setting = key.partition('.')
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with exclusive(directory / LOCK_NAME):
            if action == 'cap':
                return cap_save(setting, value)
            if action in ('add', 'remove', 'on', 'off') and setting in ListName:
                return list_save(directory, ListName(setting), action, value)
            return console_tune.Refused('This Machines action is unavailable.')
    except (OSError, ValueError, new_item.ServerUnavailable) as error:
        return console_tune.SaveFailed(str(error))


def save_applied(key: str, value: str, directory: Path) -> bool:
    """Tell if the live settings hold the result of a price cap or list action."""
    action, _, setting = key.partition('.')
    if action == 'cap':
        return conf.decimal(conf.read(cap_document(setting)).text(key)) == conf.decimal(value)
    listed = ListName(setting)
    row = next((row for row in read_machine_lists()[listed] if row.name == value), None)
    match action:
        case 'add':
            # An addition is complete when the machine has its grant or its open deploy Task.
            return row is not None and (value in assigned_grants(directory)[listed.required_grant()]
                                        or _open_task(TaskNumber(deploy_items(directory).get(value, DeployItem('')).number)) > 0)
        case 'remove':
            return row is None
        case 'on' | 'off':
            return row is not None and row.enabled == (action == 'on')
        case _:
            return False


def money(quote: SpotQuote) -> str:
    return f'${quote.rate:.4f}'


def table(head: tuple[str, ...], rows: str, *, table_class: str = '') -> str:
    heading = ''.join(f'<th scope="col">{name}</th>' for name in head)
    return f'<table class="{table_class}"><thead><tr>{heading}</tr></thead><tbody>{rows}</tbody></table>'


def card(title: str, body: str, *, data: str = '') -> str:
    return f'<section class="card"{data}><h2>{title}</h2>{body}</section>'


def kind_icon(kind: instance_catalog.Kind) -> str:
    glyph = ('<path d="M7 17h10a4 4 0 0 0 0-8h-1A5 5 0 0 0 6 9a4 4 0 0 0 1 8Z"/>'
             + ('<path class="bolt" d="m18 10-6 7h4l-1 5 6-7h-4Z"/>' if kind is not instance_catalog.Kind.CPU else ''))
    return f'<span class="kind">{icon(glyph)}{kind}</span>'


def icon(paths: str) -> str:
    return (f'<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" '
            f'stroke-width="1.7" stroke-linejoin="round">{paths}</svg>')


def lane_box(limit: target_config.LaneLimit, *, key: str, label: str, switch: str, enabled: bool) -> str:
    count = target_config.lane_count(limit)
    value = str(count)
    if not key:
        return f'<span class="lane"><span>−</span><strong>{value}</strong><span>+</span></span>'
    inactive = '' if enabled else ' inert'
    down = ' disabled' if count == 0 else ''
    label = escape(label)
    return (f'<span class="lane" data-lane="{escape(key)}" data-shown="{value}" data-owner="{escape(switch)}"{inactive}>'
            f'<button type="button" data-step="-1" aria-label="Decrease {label}"{down}>−</button>'
            f'<input aria-label="{label}" title="Enter a count" value="{value}">'
            f'<button type="button" data-step="1" aria-label="Increase {label}">+</button></span>')


def switch_control(group: SwitchGroup, name: str, switch: SwitchSetting, registry: conf.ConfigRead) -> str:
    key = f'enabled.{switch.target}'
    value = console_tune.build_setting_value(registry, key, console_tune.LanePage.MACHINES)
    enabled = registry.value(key, conf.on_off, default=False)
    return setting_controls.switch(switch.label, on=enabled, disabled=value is None,
        binding=setting_controls.SwitchData(setting_controls.SwitchHook.MACHINE_SETTING, switch_id(group, name)))


def shown_cap(cap: Decimal) -> Decimal:
    """Show two decimal places unless the cap needs more."""
    return Decimal(format(cap, '.2f')) if cap == round(cap, 2) else cap


def real_limit(caps: hana_placement_adapter.HanaLaneCaps) -> str:
    """Tell which types have a lower cap than the lane. Name the types unless one cap applies to all."""
    lower = {name: f'${shown_cap(cap):f}' for name, cap in caps.types.items() if cap < caps.lane}
    if not lower:
        return ''
    if len(set(caps.types.values())) == 1:
        return f'Real limit: {next(iter(lower.values()))}'
    return 'Real limit: ' + ', '.join(f'{name} {cap}' for name, cap in lower.items())


def real_limit_line(settings: conf.ConfigRead, lane: str) -> str:
    """Render the real limit of a Hana lane. The line is empty when no type has a lower cap."""
    if lane.removesuffix(GPU_TESTS) != HANA_LANES:
        return ''
    try:
        text = real_limit(hana_placement_adapter.hana_lane_caps(settings, gpu_tests=lane.endswith(GPU_TESTS)))
    except (OSError, ValueError):
        # A lane with invalid settings refuses all runs, so it has no limit to show.
        text = ''
    return f'<span class="note" data-real-limit="{escape(lane)}">{escape(text)}</span>'


def hana_unused_types(settings: conf.ConfigRead) -> frozenset[str]:
    try:
        return hana_placement_adapter.hana_types_outside_map(settings)
    except (OSError, ValueError):
        return frozenset()


def cap_box(config: conf.ConfigRead, name: str, label: str) -> str:
    key = f'cap.{name}'
    cap = config.value(key, aws_machines.spot_cap, recover_invalid=False)
    setting = config.settings.get(config.effective_key(key)) if isinstance(config.settings, dict) else None
    bounds = setting.limit.removeprefix('# range:').split('..') if setting and setting.limit.startswith('# range:') else ()
    minimum = conf.decimal(bounds[0].strip()) if bounds and bounds[0].strip() else Decimal(0)
    amount = setting_controls.amount_box(name, '', '', minimum=minimum, step=Decimal('0.01') if cap == round(cap, 2) else Decimal('0.001'),
                                         value=shown_cap(cap))
    if bounds and bounds[1].strip():
        amount = amount.replace('<input ', f'<input max="{conf.decimal(bounds[1].strip()):f}" ', 1)
    return amount.replace('<input ', f'<input aria-label="{escape(label)} cap per hour in USD" ', 1)


def usage_card(registry: conf.ConfigRead, settings: conf.ConfigRead, editable: Mapping[str, str]) -> str:
    rows: list[str] = []
    for usage in usages(registry):
        amount = cap_box(registry, usage.cap, usage.label) + real_limit_line(settings, usage.cap)
        switch = SwitchSetting(usage.label, usage.switch)
        toggle = switch_control(SwitchGroup.AWS, aws_switch_name(usage.switch), switch, registry)
        target, _, repository = usage.cap.partition('.')
        gpu_tests = repository.endswith(GPU_TESTS)
        repository = repository.removesuffix(GPU_TESTS)
        key = target_config.lane_key(target, repository, gpu_tests=gpu_tests)
        limit = target_config.lane_limit(registry, target, repository, gpu_tests=gpu_tests)
        label = 'Shared Hana lanes' if usage.cap == HANA_LANES else f'{usage.label} lanes'
        box = lane_box(limit, key=key if key in editable else '', label=label,
                       switch=switch_id(SwitchGroup.AWS, aws_switch_name(target)),
                       enabled=target_config.target_enabled(registry, target))
        rows.append(f'<tr><th scope="row">{escape(usage.label)}</th><td>{kind_icon(usage.kind)}</td>'
                    + f'<td>{box}</td><td>{amount}</td><td>{toggle}</td></tr>')
    trial = cap_box(settings, 'trial', 'Trial')
    rows.append(f'<tr><th scope="row">Trial cap</th><td></td><td></td><td>{trial}</td><td></td></tr>')
    return card('AWS usage', table(('Usage', 'Kind', 'Lanes', 'Cap / hr', 'Enabled'), ''.join(rows), table_class='usage')
                + '<p class="note">Hana CPU runs and GPU tests share the Hana lanes. GPU tests also use the GPU lane limit.</p>')


@cache
def machine_symbols() -> str:
    """Use the machine icons from the Builds page."""
    source = Path(__file__).resolve().parents[1] / 'build_queue' / 'memory_live.html'
    markup = source.read_text(encoding='utf-8')
    start = markup.index('<svg width="0" height="0"')
    end = markup.index('</svg>', start) + len('</svg>')
    return markup[start:end]


def local_icon(role: LocalRole) -> str:
    symbol = 'linux' if role is LocalRole.HOME else 'apple'
    main = f'<svg aria-hidden="true"><use href="#machine-{symbol}"></use></svg>'
    badge = ('<svg class="local-badge" aria-hidden="true"><use href="#machine-linux"></use></svg>'
             if role is LocalRole.GUEST else '')
    return f'<span class="local-icon">{main}{badge}</span>'


def local_card(registry: conf.ConfigRead, editable: Mapping[str, str]) -> str:
    switches = local_switches(registry)
    columns = tuple((role, switches[role]) for role in LocalRole if role in switches)
    headings = (limits_view.PAGE_WORDS['repository'],
                *(f'<span class="local-name" data-local-role="{role}">{local_icon(role)}{escape(switch.label)}</span>'
                  + switch_control(SwitchGroup.LOCAL, switch.target, switch, registry) for role, switch in columns))
    names = tuple(switch.target for _, switch in columns)
    limits = {name: local_lanes(registry, name) for name in names}
    repositories = dict.fromkeys(registry.value('repositories', str, default='').split())
    for lanes in limits.values():
        repositories.update(dict.fromkeys(lanes))
    rows: list[str] = []
    ordered = dict.fromkeys(name.removesuffix(GPU_TESTS) for name in repositories)
    for repository in (key for name in ordered for key in (name, name + GPU_TESTS) if key in repositories):
        gpu_tests = repository.endswith(GPU_TESTS)
        base_repository = repository.removesuffix(GPU_TESTS)
        label = base_repository + ' GPU tests' if gpu_tests else repository
        cells: list[str] = []
        for name in names:
            configured_lanes = limits[name]
            key = target_config.lane_key(name, base_repository, gpu_tests=gpu_tests)
            cells.append(lane_box(configured_lanes.get(repository, target_config.ClosedLane()),
                                  key=key if key in editable else '', label=f'{label} lanes on {name}',
                                  switch=switch_id(SwitchGroup.LOCAL, name),
                                  enabled=target_config.target_enabled(registry, name)))
        rows.append(f'<tr><th scope="row">{escape(label)}</th>' + ''.join(f'<td>{cell}</td>' for cell in cells) + '</tr>')
    return card('Local lanes', table(headings, ''.join(rows), table_class='local')
                + '<p class="note">0 means no lane.</p>')


def machine_card(key: ListName, rows: tuple[ListedType, ...], grants: AssignedGrants,
                 prices: Mapping[str, SpotQuote], tasks: Mapping[str, DeployItem], hana_unused: frozenset[str]) -> str:
    rendered: list[str] = []
    for row in rows:
        name = escape(row.name)
        mismatch = key.mismatch(aws_machines.machine_kind(row.kind.lower()), row.name, row.vcpus)
        granted = has_grant(grants, key, row)
        toggle = setting_controls.switch(row.name, on=row.enabled and granted,
                                         disabled=not granted or bool(mismatch and not row.enabled),
                                         binding=setting_controls.SwitchData(setting_controls.SwitchHook.MACHINE_TYPE, row.name))
        task = tasks.get(row.name, DeployItem(''))
        status = ''
        if mismatch:
            status = f'<span class="deploy">{escape(mismatch)}</span>'
        elif not granted:
            status = '<span class="deploy">Needs deploy</span>'
            if task.number:
                status += f'<span class="deploy-item">List {task.number}</span>'
            else:
                status += '<button class="deploy-retry" type="button" data-retry>File task</button>'
        elif row.name in hana_unused:
            # The style shows this note only while the switch is on.
            status = f'<span class="deploy" data-hana-unused>{HANA_UNUSED}</span>'
        quote = prices.get(row.name)
        price, zone = (money(quote), escape(quote.zone)) if quote is not None else ('-', 'No quote')
        enabled = f'<span class="machine-enabled">{toggle}<span>{status}</span></span>' if status else toggle
        disable_when_off = ' data-disable-when-off' if mismatch else ''
        rendered.append(f'<tr data-type="{name}" tabindex="0"{disable_when_off}><th scope="row">{name}</th>'
                        + f'<td>{kind_icon(row.kind)}</td>'
                        + f'<td>{row.vcpus}</td><td>{price}</td><td>{zone}</td><td>{enabled}</td></tr>')
    headings = ('Instance', 'Kind', 'vCPU', 'Lowest Spot / hr', 'Zone', 'Enabled')
    last = f' title="{LAST_ROW}"' if len(rows) == 1 else ''
    actions = (f'<div class="list-actions"><button type="button" data-add aria-label="Add to {key}" aria-haspopup="dialog">+</button>'
               f'<button type="button" data-remove aria-label="Remove from {key}"{last} disabled>−</button></div>')
    return card(f'<code>{key}</code>', table(headings, ''.join(rendered), table_class='prices') + actions,
                data=f' data-list="{key}"')


SEARCH = '''
<dialog id="machine-search" aria-labelledby="search-title">
  <h2 id="search-title">Add to <code></code></h2>
  <input type="search" aria-label="Search AWS instance types" placeholder="Search AWS instance types" autocomplete="off">
  <p id="catalog-status" class="note" aria-live="polite"></p>
  <table class="results"><thead><tr><th>Instance</th><th>Kind</th><th>vCPU</th>
    <th>Lowest Spot / hr</th><th>Status</th></tr></thead><tbody></tbody></table>
  <div class="search-actions"><output aria-live="polite"></output><button type="button" data-cancel>Cancel</button>
    <button type="button" data-choose disabled>Add</button></div>
</dialog>
'''


def render(directory: Path, *, now: float | None = None,
           read_lists: Callable[[], MachineLists] = read_machine_lists) -> bytes:
    read_at = time.time() if now is None else now
    started = time.perf_counter()
    registry = conf.read(REGISTRY)
    spot = spot_snapshot(directory, read_at)
    zone = user_zone()
    date = datetime.fromtimestamp(read_at, zone).strftime('%d %b %Y')
    spot_status = (f'Spot prices at {datetime.fromtimestamp(spot.latest_at, zone):%H:%M}'
                   if isinstance(spot.latest_at, int) else 'No current Spot prices')
    grants = assigned_grants(directory)
    task_rows = deploy_items(directory)
    if any(task.number for task in task_rows.values()):
        numbers = {item.number for item in open_tasks()}
        task_rows = {name: task for name, task in task_rows.items() if task.number in numbers}
    notice = ''
    lists: MachineLists
    try:
        lists = read_lists()
    except conf.Unusable as error:
        lists = {}
        notice = f'<p class="note">{escape(str(error))}</p>'
    editable = console_tune.editable_lanes(registry, console_tune.LanePage.MACHINES)
    settings = aws_machines.read_configuration()
    hana_unused = hana_unused_types(settings)
    content = (usage_card(registry, settings, editable) + local_card(registry, editable)
               + ''.join(machine_card(key, lists.get(key, ()), grants, spot.quotes, task_rows, hana_unused) for key in ListName))
    icons = ''.join(f'<template data-kind="{kind}">{kind_icon(kind)}</template>' for kind in instance_catalog.Kind)
    body = (f'<style>{setting_controls.STYLE}{STYLE}</style>{machine_symbols()}{icons}'
            + '<h1 class="page-title">Machines</h1>'
            + f'<p class="page-status"><span>Configuration snapshot</span><span>{date}</span><span>{spot_status}</span></p>{notice}'
            + f'<div class="machine-grid">{content}</div>{SEARCH}'
            + f'<script>{page_frame.HELD_SEND_SCRIPT}{setting_controls.REQUEST_SCRIPT}{SCRIPT}</script>')
    document = change_page.document(body, 'Machines').replace(b'<main>', b'<main class="page-wide machines" data-page-facts>', 1)
    return page_frame.rendered(document, started, read_at)


STYLE = '''
main.machines { max-width:none; margin:0; padding:22px 32px 18px; overflow-wrap:normal; }
.machines .page-title { margin-bottom:4px; }
.machines .page-status { margin:0 0 18px; }
.machine-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:14px; }
.machine-grid .card { margin:0; padding:15px 18px 13px; min-width:0;
 border:1px solid var(--line); border-radius:12px; background:var(--card); }
.machine-grid .card h2, #machine-search h2 { margin:0 0 10px; font-size:1rem; }
.machines table { border-collapse:collapse; table-layout:fixed; width:100%; font-size:.875rem; }
.machines :is(th,td) { box-sizing:border-box; border:1px solid var(--line); padding:4px 10px; text-align:left; vertical-align:middle; }
.machines thead th { background:color-mix(in srgb,var(--line) 25%,var(--card)); color:var(--ink-2); }
.machines tbody th { font-weight:600; overflow-wrap:anywhere; }
.machines .note { margin:10px 0 0; color:var(--ink-2); font-size:.8rem; }
.machines .kind { display:flex; align-items:center; gap:5px; white-space:nowrap; }
.machines .kind svg { width:18px; height:18px; flex:none; color:#d8a476; }
.machines .kind .bolt { fill:#f2c25e; stroke:#f2c25e; }
.machines .lane { display:inline-grid; vertical-align:middle; grid-template-columns:23px 38px 23px;
 height:26px; border:1px solid var(--line); border-radius:5px; background:var(--bg); }
.machines .lane > * { display:grid; place-items:center; margin:0; padding:0; border:0; min-height:0;
 background:transparent; color:inherit; font:inherit; }
.machines .lane > :is(strong,input) { font-weight:600; border-inline:1px solid var(--line); }
.machines .lane > input { box-sizing:border-box; width:100%; min-width:0; text-align:center; }
.machines .lane[inert] { opacity:.5; }
.machines .lane > span, .machines .lane > button:disabled { opacity:.55; }
.machines .lane > button:not(:disabled) { cursor:pointer; }
.machines .usage :is(td, th) { height:43px; }
.machines .usage th:first-child { width:32%; }
.machines .usage th:nth-child(2) { width:12%; }
.machines .usage th:nth-child(3) { width:19%; }
.machines .usage th:nth-child(4) { width:24%; }
.machines .usage th:nth-child(5) { width:13%; }
.machines .usage :is(th,td):nth-child(4) { text-align:right; }
.machines .setting-amount { justify-content:flex-end; white-space:nowrap; font-size:.75rem; gap:4px 7px; }
.machines .setting-amount span:empty { display:none; }
.machines .setting-amount-box { padding:3px 7px; font-size:.875rem; border-radius:5px; }
.machines .setting-amount input { font-size:inherit; width:4.8ch; text-align:right; }
.machines .note[data-real-limit] { display:block; margin:3px 0 0; }
.machines .note[data-real-limit]:empty { display:none; }
.machines .local tbody :is(th,td) { padding-block:1px; }
.machines .local th:first-child { width:30%; }
.local-name { display:flex; align-items:center; gap:6px; white-space:nowrap; margin-bottom:3px; }
.local-icon { position:relative; display:inline-flex; width:23px; height:22px; align-items:center; }
.local-icon svg { width:20px; height:20px; }
.local-icon svg.local-badge { position:absolute; right:0; bottom:0; width:12px; height:12px; }
.local-name[data-local-role=home] { color:#b79ae9; }
.local-name:is([data-local-role=native],[data-local-role=guest]) { color:#b2cb72; }
.machines .prices :is(td,th) { height:32px; }
.prices th:nth-child(1) { width:21%; } .prices th:nth-child(2) { width:11%; }
.prices th:nth-child(3) { width:9%; } .prices th:nth-child(4) { width:19%; }
.prices th:nth-child(5) { width:16%; } .prices th:nth-child(6) { width:24%; }
.machines .prices :is(td,th):is(:nth-child(3),:nth-child(4)),
.machines .results :is(td,th):is(:nth-child(3),:nth-child(4)) { text-align:right; }
.machines :is(.prices,.results) td:is(:nth-child(3),:nth-child(4)) { font-weight:600; }
.machines .prices td:nth-child(5) { white-space:nowrap; }
.machines .prices td:last-child { white-space:normal; }
.machines .prices tr[data-type], .machines .results tr[data-option] { cursor:pointer; }
.machines tr[data-selected] > * { background:color-mix(in srgb,var(--accent) 16%,var(--card)); }
.machine-enabled { display:inline-flex; align-items:center; gap:6px; }
.deploy, .deploy-item { display:block; font-size:.75rem; white-space:nowrap; line-height:1.3; }
.deploy { color:#d8a476; }
:is([data-disable-when-off] .deploy, .deploy[data-hana-unused]) { white-space:normal; }
[role=switch][aria-checked=false] + span > [data-hana-unused] { display:none; }
.machines button.deploy-retry { margin:0; padding:0; min-height:0; font-size:.75rem;
 color:var(--accent); border:0; background:none; cursor:pointer; }
.list-actions { display:flex; margin-top:11px; }
.machines :is(.list-actions,.search-actions) button { margin:0; min-height:0; border:1px solid var(--line);
 font:inherit; color:var(--ink); background:var(--bg); cursor:pointer; }
.machines .list-actions button { width:34px; height:28px; padding:0; border-radius:5px 0 0 5px; }
.machines .list-actions button+button { border-left:0; border-radius:0 5px 5px 0; }
.machines button:disabled { cursor:default; opacity:.6; }
#machine-search { box-sizing:border-box; width:min(620px,calc(100vw - 32px)); max-height:calc(100vh - 44px);
 padding:20px; color:var(--ink); background:var(--card); border:1px solid var(--line); border-radius:12px;
 box-shadow:0 22px 68px rgb(0 0 0 / 55%); }
#machine-search::backdrop { background:rgb(0 0 0 / 57%); }
#machine-search input { width:100%; box-sizing:border-box; height:38px; padding:0 10px; color:var(--ink);
 background:var(--bg); border:1px solid var(--line); border-radius:6px; font:inherit; }
#machine-search input:focus-visible { outline:2px solid var(--accent); outline-offset:1px; }
#catalog-status:empty { display:none; }
.machines .results :is(th,td) { padding-block:4px; }
.machines .save-error { display:block; color:var(--ink); font-size:.8rem; overflow-wrap:anywhere; }
.machines [aria-busy=true] { opacity:.55; }
.machines .results { margin-top:12px; min-width:475px; }
.results th:nth-child(1) { width:29%; } .results th:nth-child(2) { width:14%; }
.results th:nth-child(3) { width:11%; } .results th:nth-child(4) { width:26%; white-space:nowrap; }
.results th:nth-child(5) { width:20%; }
.results tr[data-in-list] { color:var(--ink-3); }
.search-actions { display:flex; align-items:center; justify-content:flex-end; gap:8px; margin-top:14px; }
.machines .search-actions button { min-height:31px; padding:5px 14px; border-radius:6px; }
.machines .search-actions [data-choose] { color:var(--filter-selected-ink); background:var(--filter-selected-bg); }
.search-actions output { margin-right:auto; color:var(--ink-2); font-size:.8rem; }
/* Two columns need a page of 1417px for the longest machine and zone names; the window adds the scrollbar. */
@media(max-width:1435px) { .machine-grid { grid-template-columns:1fr; } }
@media(max-width:640px) {
 main.machines { padding:12px; }
 .machine-grid .card { overflow-x:auto; }
 .machine-grid table { min-width:565px; }
}
'''


SCRIPT = latest_save.SCRIPT + r'''
(() => {
 const page = document.querySelector('.machines');
 const dialog = page.querySelector('dialog');
 const input = dialog.querySelector('input');
 const results = dialog.querySelector('tbody');
 const choose = dialog.querySelector('[data-choose]');
 const catalogStatus = dialog.querySelector('#catalog-status');
 let activeList, selected, catalog;
 let searchRequest = 0;
 let pending = Promise.resolve();
 const edits = new Map();
 let limitRequest = 0;

 function notice(item,text) {
  const cell = item.closest('td,th,.list-actions');
  let output = cell.querySelector('.save-error');
  if (!text) {
   output?.remove();
   return;
  }
  if (!output) {
   output = document.createElement('span');
   output.className = 'save-error';
   output.setAttribute('role','alert');
   cell.append(output);
  }
  output.textContent = text;
 }

 async function readPage() {
  const response = await fetch('/machines',{cache:'no-store'});
  if (!response.ok) throw new Error('Machines is unavailable.');
  return new DOMParser().parseFromString(await response.text(),'text/html');
 }

 // The server finds the real limits. Each save that can change them reads them again.
 async function refreshRealLimits(control) {
  const request = ++limitRequest;
  try {
   const doc = await readPage();
   if (request !== limitRequest) return;
   for (const line of page.querySelectorAll('[data-real-limit]')) {
    const updated = doc.querySelector('[data-real-limit="' + CSS.escape(line.dataset.realLimit) + '"]');
    line.textContent = updated?.textContent ?? '';
   }
  } catch {
   if (request === limitRequest) notice(control,'Refresh Machines to see the real limit.');
  }
 }

 // The saves of this page go one at a time. A newer choice replaces a waiting one of the same setting.
 function save(key,value,control,stored,show,fields,afterSave) {
  if (!edits.has(key)) {
   const edit = {control,press:0};
   const choose = pageLatestSave({
    saved:stored, show, failed:error => notice(edit.control,error.message),
    async send(next) {
     const press = ++edit.press;
     const request = pending.then(() => press === edit.press
      ? requestSettingSave({page:'machines',...fields(next,stored)}) : {result:{replaced:true}});
     pending = request.catch(() => {});
     const {response,result} = await request;
     if (result.replaced) return result;
     if (typeof result.live_value === 'string') {
      stored = result.live_value;
      choose.saved(stored);
     } else if (response.ok) stored = next;
     if (!response.ok) throw new Error(result.reason || 'The setting could not be saved.');
     notice(edit.control,'');
     afterSave?.(edit.control);
     return stored;
    }
   });
   edit.choose = choose;
   edits.set(key,edit);
  }
  const edit = edits.get(key);
  notice(edit.control,'');
  edit.control = control;
  edit.choose(value);
 }

 function laneEdit(lane,value) {
  const key = lane.dataset.lane;
  delete lane.querySelector('input').dirty;
  save(key,value,lane,lane.dataset.shown,current => {
   for (const cell of page.querySelectorAll('[data-lane="' + CSS.escape(key) + '"]')) {
    const input = cell.querySelector('input');
    if (!input.dirty) input.value = current;
    cell.dataset.shown = current;
    cell.querySelector('[data-step="-1"]').disabled = current === '0';
   }
  },(value,shown_value) => ({key,value,shown_value}));
 }

 function switchEdit(button,row,list) {
  if (button.disabled) return;
  const id = button.dataset.switch;
  const key = id ? 'switch.' + id : row.dataset.type;
  const stored = button.ariaChecked === 'true' ? 'on' : 'off';
  const value = stored === 'on' ? 'off' : 'on';
  save(key,value,button,stored,current => {
   const on = current === 'on';
   button.ariaChecked = String(on);
   if (id) {
    for (const other of page.querySelectorAll('[data-switch]')) {
     if (other.dataset.switch === id) other.ariaChecked = button.ariaChecked;
    }
    for (const lane of page.querySelectorAll('[data-owner]')) {
     if (lane.dataset.owner === id) lane.inert = !on;
    }
   } else if (button.closest('[data-disable-when-off]')) {
    button.disabled = !on;
   }
  },(value,shown_value) => id ? {key,value,shown_value} : {key:value + '.' + list.dataset.list,value:key},
  id ? undefined : refreshRealLimits);
 }

 function listAction(action,list,name,fromSearch = false) {
  const selector = '[data-type="' + CSS.escape(name) + '"]';
  const remove = list.querySelector('[data-remove]');
  const add = list.querySelector('[data-add]');
  let row = list.querySelector(selector);
  notice(add,'');
  if (fromSearch) {
   const option = results.querySelector('[data-selected]');
   row = option.cloneNode(true);
   row.removeAttribute('data-selected');
   row.removeAttribute('data-option');
   row.dataset.type = name;
   row.lastElementChild.textContent = '-';
   row.insertCell().textContent = 'Saving…';
   list.querySelector('tbody').append(row);
   dialog.close();
  } else if (action === 'remove') {
   row.hidden = true;
   row.removeAttribute('data-selected');
   remove.disabled = true;
  } else {
   const retry = row.querySelector('[data-retry]');
   retry.disabled = true;
   retry.textContent = 'Filing…';
  }
  row.ariaBusy = 'true';
  pending = pending.then(async () => {
   let saved = false;
   try {
    const key = action + '.' + list.dataset.list;
    const {response,result} = await requestSettingSave({page:'machines',key,value:name});
    saved = response.ok;
    if (action === 'remove') {
     if (saved) {
      edits.delete(name);
      row.remove();
      void refreshRealLimits(add);
     }
     else throw new Error(result.reason);
    } else {
     const doc = await readPage();
     const updated = doc.querySelector(selector);
     if (updated) {
      row.replaceWith(updated);
      row = updated;
      saved = true;
     }
     if (!response.ok) throw new Error(result.reason);
     if (!updated) throw new Error('Refresh Machines to see the saved row.');
     remove.removeAttribute('title');
    }
   } catch (error) {
    if (fromSearch && !saved) {
     row.remove();
     notice(add,name + ': ' + error.message);
    } else {
     row.hidden = false;
     const retry = row.querySelector('[data-retry]');
     if (retry) {
      retry.disabled = false;
      retry.textContent = 'File task';
     }
     notice(row.querySelector('th'),error.message);
    }
   } finally {
    row.ariaBusy = 'false';
   }
  });
 }

 function select(row) {
  if (row.ariaBusy === 'true') return;
  const list = row.closest('[data-list]');
  list.querySelector('[data-selected]')?.removeAttribute('data-selected');
  row.setAttribute('data-selected','');
  const remove = list.querySelector('[data-remove]');
  remove.disabled = list.querySelectorAll('[data-type]:not([hidden]):not([aria-busy=true])').length < 2;
 }

 function rank(name, query) {
  if (name.startsWith(query)) return 0;
  if (name.includes(query)) return 1;
  let matched = 0;
  for (const letter of name) if (letter === query[matched]) matched++;
  return matched === query.length ? 2 : -1;
 }

 function pick(row) {
  results.querySelector('[data-selected]')?.removeAttribute('data-selected');
  row?.setAttribute('data-selected','');
  selected = row?.dataset.option;
  choose.disabled = !selected;
 }

 function resultRow(item, listed) {
  const row = document.createElement('tr');
  const refusal = item.add_refusal || item.list_refusals?.[activeList.dataset.list];
  if (listed) row.dataset.inList = '';
  else if (!refusal) row.dataset.option = item.name;
  const heading = document.createElement('th');
  heading.scope = 'row';
  heading.textContent = item.name;
  row.append(heading);
  const label = refusal || (listed ? 'In list' : item.offered_at_home ? '' : 'Outside home region');
  const kind = page.querySelector('template[data-kind="' + CSS.escape(item.kind) + '"]');
  const kindCell = row.insertCell();
  if (kind) kindCell.append(kind.content.cloneNode(true));
  else kindCell.textContent = item.kind;
  for (const value of [item.vcpus,item.spot,label]) row.insertCell().textContent = value;
  return row;
 }

 function draw() {
  if (!catalog) return;
  const query = input.value.toLowerCase().replace(/\s+/g,'');
  const listed = new Set([...page.querySelectorAll('[data-type]')].map(row => row.dataset.type));
  const matches = catalog.types.map(item => ({item,order:rank(item.name,query)}))
   .filter(({order}) => order >= 0).sort((a,b) => a.order - b.order ||
    a.item.name.split('.')[0].localeCompare(b.item.name.split('.')[0]) || a.item.vcpus - b.item.vcpus ||
    a.item.name.localeCompare(b.item.name));
  results.replaceChildren(...matches.slice(0,12).map(({item}) => resultRow(item,listed.has(item.name))));
  dialog.querySelector('output').textContent = matches.length > 12 ? '12 of ' + matches.length + ' matches'
   : matches.length === 1 ? '1 match' : matches.length + ' matches';
  pick([...results.querySelectorAll('[data-option]')].find(row => row.dataset.option === selected)
       ?? results.querySelector('[data-option]'));
 }

 async function loadCatalog(request) {
  try {
   const response = await fetch('/machines/catalog',{cache:'no-store'});
   if (!response.ok) throw new Error('The AWS instance catalog is unavailable.');
   const value = await response.json();
   if (!dialog.open || request !== searchRequest) return;
   catalog = value;
   if (catalog.read_at) draw();
   if (catalog.refreshing) {
    catalogStatus.textContent = catalog.read_at ? '' : 'Reading AWS instance types…';
    setTimeout(() => { if (dialog.open && request === searchRequest) void loadCatalog(request); },1000);
   } else if (catalog.refresh_failed && catalog.read_at) {
    catalogStatus.textContent = 'AWS refresh failed. Catalog read at ' + catalog.read_at + '.';
   } else {
    catalogStatus.textContent = catalog.read_at ? '' : 'The AWS instance catalog is unavailable.';
   }
  } catch (error) {
   if (dialog.open && request === searchRequest) catalogStatus.textContent = error.message;
  }
 }

 function open(list) {
  activeList = list;
  dialog.querySelector('h2 code').textContent = list.dataset.list;
  input.value = '';
  results.replaceChildren();
  dialog.querySelector('output').textContent = '';
  pick();
  catalog = undefined;
  catalogStatus.textContent = 'Reading AWS instance types…';
  dialog.showModal();
  input.focus();
  void loadCatalog(++searchRequest);
 }

 page.addEventListener('click', event => {
  const button = event.target.closest('button');
  const row = event.target.closest('tr[data-type]');
  const list = event.target.closest('[data-list]');
  if (button?.dataset.switch || button?.hasAttribute('data-machine-switch')) {
   switchEdit(button,row,list);
  } else if (button?.dataset.step) {
   const lane = button.closest('[data-lane]');
   const typed = lane.querySelector('input').value;
   if (!/^[0-9]+$/.test(typed)) return;
   const count = BigInt(typed) + BigInt(button.dataset.step);
   laneEdit(lane,String(count < 0n ? 0n : count));
  } else if (button?.hasAttribute('data-add')) {
   open(list);
  } else if (button?.hasAttribute('data-remove') && !button.disabled) {
   listAction('remove',list,list.querySelector('[data-selected]').dataset.type);
  } else if (button?.hasAttribute('data-retry')) {
   listAction('add',list,row.dataset.type);
  } else if (row) {
   select(row);
  }
 });
 page.addEventListener('keydown', event => {
  if (event.target.matches('tr[data-type]') && ['Enter',' '].includes(event.key)) {
   event.preventDefault();
   select(event.target);
  }
 });
 page.addEventListener('input', event => {
  if (event.target.matches('.setting-amount input,[data-lane] input')) event.target.dirty = true;
 });
 page.addEventListener('change', event => {
  const amount = event.target;
  if (amount.matches('.setting-amount input')) {
   const value = amount.value;
   const key = 'cap.' + amount.id;
   delete amount.dirty;
   save(key,value,amount,amount.defaultValue,current => {
    if (!amount.dirty) amount.value = current;
   },value => ({key,value}),amount.closest('td').querySelector('[data-real-limit]') ? refreshRealLimits : undefined);
  } else if (amount.matches('[data-lane] input')) {
   laneEdit(amount.closest('[data-lane]'),amount.value.trim());
  }
 });
 results.addEventListener('click', event => {
  const row = event.target.closest('[data-option]');
  if (row) pick(row);
 });
 dialog.querySelector('[data-cancel]').addEventListener('click', () => dialog.close());
 choose.addEventListener('click', () => { if (selected) listAction('add',activeList,selected,true); });
 input.addEventListener('input',draw);
 input.addEventListener('keydown', event => {
  if (event.key === 'Enter') {
   event.preventDefault();
   choose.click();
  } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
   event.preventDefault();
   const rows = [...results.querySelectorAll('[data-option]')];
   const index = rows.findIndex(row => row.dataset.option === selected);
   const next = index + (event.key === 'ArrowDown' ? 1 : -1);
   pick(rows[Math.max(0,Math.min(next,rows.length-1))]);
  }
 });
})();
'''
