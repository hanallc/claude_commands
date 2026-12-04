"""Private configuration and fixed times for cost tests."""
from __future__ import annotations

from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import json
import os
import re
from decimal import Decimal
from pathlib import Path
import subprocess
import tempfile
from typing import cast, override
import unittest
from unittest import mock

from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.lib import conf, process_stop
from scripts.lib.fsync_test_support import fsync_skipped
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.aws_target import ledger


REAL_RUN = subprocess.run
REAL_POPEN = subprocess.Popen
FIXTURES = Path(__file__).with_name('fixtures')
_START_LIMIT_NOTICE_DELIVERY = ledger.CostLedger.start_limit_notice_delivery
_SEND_LIMIT_EVENT = ledger.send_limit_event


def _deliver_limit_notices_now(book: ledger.CostLedger, settings_path: Path, now: float,
                               notify: Callable[[ledger.LimitEvent], bool] | None = None,
                               **_thread_options: bool) -> None:
    if notify is _SEND_LIMIT_EVENT:
        notify = None
    book.deliver_limit_notices(settings_path, now, notify)


def git_only(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
    """Permit private history reads and reject all AWS or build commands."""
    if arguments[0] != "git":
        raise AssertionError(f"Unexpected external command: {arguments}")
    return REAL_RUN(list(arguments), capture_output=True, text=True,
                    check=bool(options.get("check", False)), timeout=TEST_HANG_GUARD_SECS)


def instant(value: str) -> int:
    """Convert an explicit zone timestamp to an integer accounting boundary."""
    return int(datetime.fromisoformat(value).timestamp())


def numeric_settings(path: Path, values: dict[str, str]) -> None:
    """Give each private cost its explicit numeric limit."""
    lines: list[str] = []
    for line in path.read_text().splitlines():
        if line.partition('=')[0].strip() in values:
            if lines and re.fullmatch(r'# (whole|range): .*', lines[-1]):
                _ = lines.pop()
        else:
            lines.append(line)
    for key, value in values.items():
        whole = key == "cost_explorer_unchanged_reads" or key.endswith(("_seconds", "_timeout_s", "_days", ".daily_limit"))
        form = "whole" if whole else "range"
        if key in ("connect_timeout_s", "leftover_timeout_s"):
            form = "range"
        lines.extend((f"# {form}: 0..", f"{key}={value}"))
    _ = path.write_text("\n".join(lines) + "\n")


def text_setting(path: Path, key: str, value: str) -> None:
    lines = [line for line in path.read_text().splitlines()
             if line.partition("=")[0].strip() != key]
    _ = path.write_text("\n".join([*lines, f"{key}={value}"]) + "\n")


def account_fixture_path(home: Path) -> Path:
    """Return the installed account settings path under a private home."""
    return home / '.claude/config/aws_target.conf'


def install_cost_settings(path: Path) -> None:
    """Install complete settings with exact, private test prices."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_bytes((FIXTURES / 'aws_target.conf').read_bytes())


def write_gate_config(path: Path) -> None:
    """Install fixed settings for gate and GPU trial tests."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_bytes((FIXTURES / 'cloud_gate.conf').read_bytes())


def override_fixture_settings(path: Path, overrides: str) -> None:
    """Apply values to the private file and keep its limits unless overrides supply limits."""
    source = path.read_text()
    lines = source.splitlines()
    existing = conf.settings(source)
    limit_prefixes = ('# whole:', '# range:', '# one of:')
    for key, override in conf.settings(overrides).items():
        line = f'{key}={override.value}'
        current = existing.get(key)
        if override.limit.startswith(limit_prefixes):
            if current is not None and current.limit.startswith(limit_prefixes):
                lines[current.line - 1] = override.limit
            else:
                line = f'{override.limit}\n{line}'
        if current is None:
            lines.append(line)
        else:
            lines[current.line] = line
    _ = path.write_text('\n'.join(lines) + '\n')


HANA_GUEST_RUNTIME_SETTINGS = """\
# whole: 1..
control_poll_seconds=2
execution_shell=default
# whole: 1..
free_floor_gib=30
# whole: 1..
source_max_bytes=1048576
# whole: 1..
source_download_timeout_s=60
# whole: 1..
source_git_timeout_s=60
source_allowed_environment=RUST_BACKTRACE
"""


def write_hana_config(path: Path | None = None) -> Path:
    """Write fixed setup settings to the test configuration directory."""
    if path is None:
        path = conf.path('hana_aws')
    _ = path.write_text("""\
host=fixture-hana
region=us-east-2
availability_zone=us-east-2b
instance_type=m7a.2xlarge
fallback_instance_types=c7a.4xlarge,m7i.4xlarge,m6a.4xlarge
stack_name=fixture-hana
ami_id=fixture-image
ami_owner_id=000000000000
vpc_id=fixture-vpc
subnet_id=fixture-subnet
# range: 0.001..
spot_max_usd_per_hour=0.25
# range: 5e-324..
spot_ceiling_margin=0.25
# whole: 1..
root_gib=40
# whole: 1..
data_gib=300
daily_budget_usd=6
gp3_usd_per_gib_month=0.08
# whole: 1..60
guard_grace_seconds=60
# whole: 1..60
watchdog_check_seconds=1
# whole: 1..1800
permit_max_seconds=1800
# whole: 1..8
step_cpu_limit=4
# whole: 1..24
step_memory_gib=24
# whole: 1..60
mount_timeout_seconds=15
# whole: 1..
aws_timeout_s=10
# whole: 1..
result_transfer_timeout_s=83
# whole: 1..
idle_stop_seconds=600
# whole: 1..
start_timeout_seconds=120
# whole: 1..
tick_interval_s=5
# whole: 1..
controller_tick_timeout_s=45
# whole: 1..604800
control_url_seconds=3600
# whole: 1..
stop_wait_timeout_s=600
# whole: 1..
stop_poll_seconds=10
# whole: 1..
setup_idle_wait_timeout_s=1500
# whole: 1..
setup_idle_heartbeat_s=15
# whole: 1..
intent_lookup_timeout_s=120
image_upload_tool=fixture-nixos#coldsnap
# whole: 60..
image_upload_timeout_s=3600
# whole: 1..60
image_wait_interval_s=10
""" + HANA_GUEST_RUNTIME_SETTINGS)
    _ = write_config_fixture(path.with_name("build_targets.conf"), "enabled.hana-aws=off\n")
    return path


def install_aws_fixture_settings(folder: Path) -> None:
    """Install fixed AWS settings in the private folder."""
    install_cost_settings(folder / 'aws_target.conf')
    write_gate_config(folder / 'cloud_gate.conf')
    registry = folder / 'build_targets.conf'
    if not registry.exists():
        _ = write_config_fixture(registry, '')
    _ = write_hana_config(folder / 'hana_aws.conf')


def install_hana_spending_settings(path: Path) -> None:
    """Enable private Hana spending at the test price."""
    _ = write_hana_config(path)
    _ = write_config_fixture(path.with_name('build_targets.conf'), 'enabled.hana-aws=on\n')
    numeric_settings(path, {'spot_max_usd_per_hour': '0.15'})


def account_reply(arguments: Sequence[str], amount: str = '0') -> dict[str, object]:
    """Return daily usage costs for the requested UTC period."""
    period = arguments[arguments.index('--time-period') + 1]
    bounds = dict(part.split('=', 1) for part in period.split(','))
    start, end = (datetime.fromisoformat(bounds[key]) for key in ('Start', 'End'))
    days: list[dict[str, object]] = []
    while start < end:
        following = start + timedelta(days=1)
        days.append({'TimePeriod': {'Start': start.date().isoformat(), 'End': following.date().isoformat()},
                     'Estimated': False, 'Total': {}, 'Groups': [
                         {'Keys': ['USE2-SpotUsage:m7a.4xlarge'],
                          'Metrics': {'UnblendedCost': {'Amount': amount, 'Unit': 'USD'},
                                      'UsageQuantity': {'Amount': '1', 'Unit': 'Hrs'}}}]})
        start = following
    return {'ResultsByTime': days}


def charge_readings(start: int, end: int, usd: Decimal, query_usd: Decimal) -> tuple[ledger.ChargeRead, ...]:
    """Return account bills without an AWS command."""
    return tuple(ledger.ChargeRead(datetime.fromtimestamp(at, UTC).date().isoformat(), end, at, at + 86400,
                                  usd, Decimal(0), query_usd if at + 86400 == end else Decimal(0),
                                  (ledger.UsageTypeCost('USE2-SpotUsage:m7a.4xlarge', usd),), False)
                 for at in range(start, end, 86400))


def write_settled_bill(state: Path, reading: ledger.ChargeRead, settings_path: Path) -> None:
    """Write enough unchanged bill reads after the period end."""
    settings = conf.read(settings_path)
    count = settings.whole('cost_explorer_unchanged_reads')
    interval = max(1, settings.whole('cost_explorer_interval_seconds'))
    first = reading.at - (count - 1) * interval
    if first < reading.period_end:
        raise AssertionError('The first bill read must follow the period end')
    record = ledger.charge_record(reading)
    record['amount_reads'] = [{'at': first + index * interval, 'actual_usd': str(reading.actual_usd)}
                              for index in range(count)]
    charges = state / 'charges'
    charges.mkdir(exist_ok=True)
    _ = (charges / f'{reading.day}.json').write_text(json.dumps(record))


class AwsSettingsFixture(unittest.TestCase):
    root: Path = Path()
    settings: Path = Path()
    state: Path = Path()
    limit_notices: list[ledger.LimitEvent] = []

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # Complete notice writes before the next test step or cleanup.
        self.limit_notices = []
        _ = self.enterContext(mock.patch.object(ledger, 'send_limit_event', side_effect=self.keep_limit_notice))
        _ = self.enterContext(mock.patch.object(ledger.CostLedger, 'start_limit_notice_delivery', _deliver_limit_notices_now))
        # The fixture state lives in a temporary folder, so a sync to disk only costs time.
        _ = self.enterContext(fsync_skipped())
        self.settings = account_fixture_path(self.root)
        self.state = self.root / "state"
        self.state.mkdir()
        install_aws_fixture_settings(self.root)
        install_cost_settings(self.settings)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            **self.fixture_environment(), "HOME": str(self.root),
            "FOR_YOU_ACTIONS_DIR": str(self.root / "actions"),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        })))
        # Remove inherited AWS paths and credentials. The patch restores them when the test ends.
        for name in [name for name in os.environ if name.startswith("AWS_")]:
            del os.environ[name]
        # A test in a detached run must not add gate controllers to the live run slice index.
        _ = os.environ.pop(process_stop.DETACHED_SLICE_ENV, None)
        # A test tick must not start a real price read process.
        _ = self.enterContext(mock.patch('scripts.aws_target.aws_target.start_price_read'))

    def keep_limit_notice(self, event: ledger.LimitEvent) -> bool:
        self.limit_notices.append(event)
        return True

    @contextmanager
    def background_limit_notices(self) -> Generator[None]:
        """Use real background delivery in a test that controls the sender."""
        with mock.patch.object(ledger.CostLedger, 'start_limit_notice_delivery', _START_LIMIT_NOTICE_DELIVERY):
            yield

    def fixture_environment(self) -> dict[str, str]:
        return {"CONF_DIR": str(self.root)}

    def configure(self, overrides: str) -> None:
        override_fixture_settings(self.settings, overrides)

    def configure_gate(self, overrides: str) -> None:
        override_fixture_settings(self.root / 'cloud_gate.conf', overrides)

    def configure_targets(self, overrides: str) -> None:
        _ = write_config_fixture(self.root / "build_targets.conf", overrides)


class CostFixture(AwsSettingsFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        self.replace('cost_explorer_watch_days', '1')

    @override
    def fixture_environment(self) -> dict[str, str]:
        return config_environment(self.root)

    def costs(self, values: dict[str, str]) -> None:
        numeric_settings(self.settings, values)

    def text_setting(self, key: str, value: str) -> None:
        text_setting(self.settings, key, value)

    def replace(self, key: str, value: str) -> None:
        lines = self.settings.read_text().splitlines()
        for index, line in enumerate(lines):
            if line.partition("=")[0].strip() == key:
                lines[index] = f"{key}={value}"
                break
        else:
            raise AssertionError(f"Fixture setting is absent: {key}")
        _ = self.settings.write_text("\n".join(lines) + "\n")

    def remove(self, key: str) -> None:
        lines = [line for line in self.settings.read_text().splitlines()
                 if line.partition("=")[0].strip() != key]
        _ = self.settings.write_text("\n".join(lines) + "\n")

    def commit_settings(self) -> None:
        for arguments in (("init", "-q"), ("config", "user.name", "Cost fixture"),
                          ("config", "user.email", "cost@example.invalid"),
                          ("add", str(self.settings.relative_to(self.root))),
                          ("commit", "-qm", "Record valid settings")):
            _ = subprocess.run(["git", "-C", str(self.root), *arguments], check=True,
                               capture_output=True, timeout=TEST_HANG_GUARD_SECS)
