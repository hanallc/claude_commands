"""Turn the second door on or off, show it, and watch it (List 2880).

The door is a reverse ssh tunnel from this machine to an IPv6 relay. config/second_door.conf names the relay and the units.
`on` starts the relay first and the alerts last; `off` stops the alerts first.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import json
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TypedDict, cast, final

from scripts.alerts import switch
from scripts.aws_target.aws_cli import AwsCli, AwsUnavailable, aws_error_code
from scripts.lib import conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.notify import push_texts, review

TAILSCALE_ALERT = 75
DOOR_ALERT = 76
# AWS gives these codes when the caller has no right to the call, the budget block included.
NO_RIGHT_CODES = frozenset(('AccessDenied', 'AccessDeniedException', 'UnauthorizedOperation',
                            'Client.UnauthorizedOperation'))
LIVE_STATES = ('pending', 'running', 'stopping', 'stopped')


class Runner(Protocol):
    def __call__(self, arguments: Sequence[str], *, capture_output: bool, text: bool,
                 timeout: float, check: bool) -> subprocess.CompletedProcess[str]: ...


@dataclass(frozen=True)
class Relay:
    instance_id: str
    state: str
    ipv6: str


class DoorFailed(Exception):
    """A step failed; the steps before it stay done, and a second run is safe."""

    def __init__(self, line: str) -> None:
        super().__init__(line)
        self.line: str = line


class FaultState(TypedDict):
    bad_since: float | None
    alerted: bool


class WatchState(TypedDict):
    tailscale: FaultState
    door: FaultState
    update_checked: float


@dataclass(frozen=True)
class Settings:
    name: str
    sshd_unit: str
    tunnel_unit: str
    watch_timer: str
    folder: str
    state_file: str
    check_key: str
    region: str
    profile: str
    aws_timeout_seconds: float
    relay_wait_seconds: float
    poll_seconds: float
    tunnel_settle_seconds: float
    tunnel_settle_wait_seconds: float
    alert_wait_seconds: float
    update_check_interval_seconds: float
    ssh_timeout_seconds: float

    @staticmethod
    def read() -> Settings:
        door = conf.read('second_door')
        return Settings(
            name=door.text('relay.name'), region=door.text('relay.region'),
            sshd_unit=door.text('units.sshd'), tunnel_unit=door.text('units.tunnel'),
            watch_timer=door.text('units.watch_timer'), folder=door.text('paths.folder'),
            state_file=door.text('paths.state_file'), check_key=door.text('paths.check_key'),
            profile=conf.read('aws_target').text('credentials_profile'),
            aws_timeout_seconds=door.number('aws.timeout_seconds'),
            relay_wait_seconds=door.number('relay.wait_seconds'),
            poll_seconds=door.number('relay.poll_seconds'),
            tunnel_settle_seconds=door.number('tunnel.settle_seconds'),
            tunnel_settle_wait_seconds=door.number('tunnel.settle_wait_seconds'),
            alert_wait_seconds=door.number('alert.wait_seconds'),
            update_check_interval_seconds=door.number('update_check.interval_seconds'),
            ssh_timeout_seconds=door.number('ssh.timeout_seconds'))


@dataclass(frozen=True)
class Paths:
    folder: Path
    state: Path
    check_key: Path

    @staticmethod
    def home(home: Path, settings: Settings) -> Paths:
        return Paths(home / settings.folder, home / settings.state_file, home / settings.check_key)

    @property
    def relay_env(self) -> Path:
        return self.folder / 'relay.env'


def _run(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
         check: bool) -> subprocess.CompletedProcess[str]:
    return subprocess.run(arguments, capture_output=capture_output, text=text, timeout=timeout, check=check,
                          stdin=subprocess.DEVNULL)


def _fresh_fault() -> FaultState:
    return {'bad_since': None, 'alerted': False}


@final
class Door:
    def __init__(self, settings: Settings, paths: Paths, api: AwsCli, *, run: Runner = _run,
                 clock: Callable[[], float] = time.time, monotonic: Callable[[], float] = time.monotonic,
                 pause: Callable[[float], None] = time.sleep, out: Callable[[str], None] = print,
                 send: Callable[[list[str]], int] | None = None) -> None:
        self.settings = settings
        self.paths = paths
        self.api = api
        self.run = run
        self.clock = clock
        self.monotonic = monotonic
        self.pause = pause
        self.out = out
        self.send = send if send is not None else self._send

    # AWS half

    def relay(self) -> Relay:
        try:
            reply = self.api.call('describe-instances', '--filters', f'Name=tag:Name,Values={self.settings.name}',
                                  'Name=instance-state-name,Values=' + ','.join(LIVE_STATES))
        except AwsUnavailable as error:
            if aws_error_code(error) in NO_RIGHT_CODES:
                raise DoorFailed(f'relay {self.settings.name}: AWS refused the read (no right); '
                                 + f'check the relay in the console (EC2 > Instances > {self.settings.name})') from None
            raise DoorFailed(f'relay {self.settings.name}: AWS read failed: {error}') from None
        instances = [cast(dict[str, object], instance)
                     for reservation in cast(list[dict[str, object]], reply.get('Reservations', []))
                     for instance in cast(list[object], reservation.get('Instances', []))]
        if len(instances) != 1:
            raise DoorFailed(f'relay {self.settings.name}: {len(instances)} instances found, expected 1'
                             + ('; launch it with the CloudShell paste' if not instances else ''))
        instance = instances[0]
        ipv6 = ''
        for interface in cast(list[dict[str, object]], instance.get('NetworkInterfaces', [])):
            for address in cast(list[dict[str, object]], interface.get('Ipv6Addresses', [])):
                ipv6 = ipv6 or str(address.get('Ipv6Address', ''))
        state = cast(dict[str, object], instance.get('State', {}))
        return Relay(str(instance.get('InstanceId', '')), str(state.get('Name', '')), ipv6)

    def _change(self, relay: Relay, operation: str, word: str, target: str) -> Relay:
        try:
            _ = self.api.call(operation, '--instance-ids', relay.instance_id)
        except AwsUnavailable as error:
            if aws_error_code(error) in NO_RIGHT_CODES:
                again = 'door.py on again' if word == 'Start' else 'door.py off again'
                raise DoorFailed(f'relay {word.lower()} refused: no AWS right (the budget block, or the policy is not deployed); '
                                 + f'{word.lower()} {self.settings.name} in the console '
                                 + f'(EC2 > Instances > {self.settings.name} > Instance state > {word}), then run {again}') from None
            raise DoorFailed(f'relay {word.lower()} failed: {error}') from None
        return self._wait_for(target)

    def _wait_for(self, target: str) -> Relay:
        deadline = self.monotonic() + self.settings.relay_wait_seconds
        while True:
            relay = self.relay()
            if relay.state == target:
                return relay
            if self.monotonic() >= deadline:
                raise DoorFailed(f'relay {self.settings.name}: still {relay.state} after '
                                 + f'{round(self.settings.relay_wait_seconds)} s; run the command again')
            self.pause(self.settings.poll_seconds)

    # natedev half

    def _systemctl(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return self.run(['systemctl', '--user', *arguments], capture_output=True, text=True,
                        timeout=self.settings.ssh_timeout_seconds, check=False)

    def _units(self, *arguments: str) -> None:
        done = self._systemctl(*arguments)
        if done.returncode:
            raise DoorFailed(f"systemctl --user {' '.join(arguments)} failed: {(done.stderr or done.stdout).strip()}")

    def _tunnel(self) -> tuple[bool, float]:
        """Give whether the tunnel runs and for how many seconds its ssh process has run."""
        shown = self._systemctl('show', self.settings.tunnel_unit, '-p', 'ActiveState', '-p', 'ExecMainStartTimestampMonotonic')
        fields = dict(line.split('=', 1) for line in shown.stdout.splitlines() if '=' in line)
        started = int(fields.get('ExecMainStartTimestampMonotonic', '0') or '0') / 1e6
        active = fields.get('ActiveState') == 'active' and started > 0
        return active, (self.monotonic() - started if active else 0.0)

    def _tunnel_settled(self) -> bool:
        active, seconds = self._tunnel()
        return active and seconds >= self.settings.tunnel_settle_seconds

    def _alerts_on(self) -> bool:
        return self._systemctl('is-enabled', self.settings.watch_timer).stdout.strip() == 'enabled'

    def _write_relay(self, relay: Relay) -> bool:
        """Save the relay address for the tunnel unit; give True when it changed."""
        if not relay.ipv6:
            raise DoorFailed(f'relay {self.settings.name}: no IPv6 address')
        line = f'RELAY={relay.ipv6}\n'
        try:
            if self.paths.relay_env.read_text() == line:
                return False
        except FileNotFoundError:
            pass
        write_text_atomic(self.paths.relay_env, line, new_file_mode=0o600)
        return True

    def update_line(self, relay: Relay) -> str:
        """Read the relay update status through the forced-command check key."""
        try:
            done = self.run(['ssh', '-i', str(self.paths.check_key), '-o', 'IdentitiesOnly=yes', '-o', 'BatchMode=yes',
                             '-o', f'ConnectTimeout={round(self.settings.ssh_timeout_seconds)}',
                             '-o', 'StrictHostKeyChecking=accept-new',
                             '-o', f'UserKnownHostsFile={self.paths.folder / "known_hosts"}',
                             f'door-tunnel@{relay.ipv6}'],
                            capture_output=True, text=True, timeout=self.settings.ssh_timeout_seconds, check=False)
        except subprocess.TimeoutExpired:
            return 'relay updates: check timed out'
        if done.returncode:
            return f'relay updates: check failed: {(done.stderr or done.stdout).strip()}'
        return 'relay updates: ' + '; '.join(line.strip() for line in done.stdout.splitlines() if line.strip())

    def _relay_line(self, relay: Relay) -> str:
        if relay.state == 'running':
            return f'relay {self.settings.name}: running, IPv6 {relay.ipv6}'
        if relay.state == 'stopped':
            return f'relay {self.settings.name}: stopped (disk only)'
        return f'relay {self.settings.name}: {relay.state}'

    def _tunnel_line(self) -> str:
        active, seconds = self._tunnel()
        if not active:
            return 'tunnel: stopped'
        since = time.strftime('%H:%M:%S %z', time.localtime(self.clock() - seconds))
        return f'tunnel: up since {since}'

    def _alerts_line(self) -> str:
        return 'alerts: on (Tailscale down, Second door down)' if self._alerts_on() else 'alerts: off'

    # Commands

    def on(self) -> None:
        self.out('door on')
        relay = self.relay()
        if relay.state == 'stopping':
            raise DoorFailed(f'relay {self.settings.name}: stopping; run door.py on again when it has stopped')
        if relay.state == 'stopped':
            relay = self._change(relay, 'start-instances', 'Start', 'running')
        elif relay.state == 'pending':
            relay = self._wait_for('running')
        self.out(self._relay_line(relay))
        changed = self._write_relay(relay)
        self._units('daemon-reload')
        self._units('enable', '--now', self.settings.sshd_unit, self.settings.tunnel_unit)
        if changed:
            self._units('restart', self.settings.tunnel_unit)
        deadline = self.monotonic() + self.settings.tunnel_settle_wait_seconds
        while not self._tunnel_settled():
            if self.monotonic() >= deadline:
                raise DoorFailed(f'tunnel: not up for {round(self.settings.tunnel_settle_seconds)} s within '
                                 + f'{round(self.settings.tunnel_settle_wait_seconds)} s; alerts stay off; '
                                 + f'read journalctl --user -u {self.settings.tunnel_unit}')
            self.pause(self.settings.poll_seconds)
        self.out(self._tunnel_line())
        self._units('enable', '--now', self.settings.watch_timer)
        self.out(self._alerts_line())
        self.out(self.update_line(relay))

    def off(self) -> None:
        self.out('door off')
        self._units('disable', '--now', self.settings.watch_timer)
        self.paths.state.unlink(missing_ok=True)
        self.out('alerts: off')
        self._units('disable', '--now', self.settings.tunnel_unit, self.settings.sshd_unit)
        self.out('tunnel: stopped')
        relay = self.relay()
        if relay.state in ('pending', 'running'):
            if relay.state == 'pending':
                relay = self._wait_for('running')
            relay = self._change(relay, 'stop-instances', 'Stop', 'stopped')
        elif relay.state == 'stopping':
            relay = self._wait_for('stopped')
        self.out(self._relay_line(relay))

    def status(self) -> None:
        self.out('door status')
        relay = self.relay()
        self.out(self._relay_line(relay))
        self.out(self._tunnel_line())
        self.out(self._alerts_line())
        if relay.state == 'running':
            self.out(self.update_line(relay))

    # Watch

    def _tailscale_up(self) -> bool:
        try:
            done = self.run(['tailscale', 'status', '--json'], capture_output=True, text=True,
                            timeout=self.settings.ssh_timeout_seconds, check=False)
            raw = cast(object, json.loads(done.stdout))
        except (subprocess.TimeoutExpired, ValueError, OSError):
            return False
        if not isinstance(raw, dict):
            return False
        status = cast(dict[str, object], raw)
        own = status.get('Self')
        return (status.get('BackendState') == 'Running' and isinstance(own, dict)
                and cast(dict[str, object], own).get('Online') is True)

    def _read_state(self) -> WatchState:
        try:
            raw = cast(object, json.loads(self.paths.state.read_text()))
        except (FileNotFoundError, ValueError):
            raw = None
        if isinstance(raw, dict) and {'tailscale', 'door', 'update_checked'} <= set(cast(dict[str, object], raw)):
            return cast(WatchState, cast(object, raw))
        return {'tailscale': _fresh_fault(), 'door': _fresh_fault(), 'update_checked': 0.0}

    def _send(self, argv: list[str]) -> int:
        return self.run(argv, capture_output=True, text=True, timeout=review.user_send_seconds(), check=False).returncode

    def _push(self, alert: int, text_id: str, minutes: int) -> bool:
        if not switch.allowed(alert):
            return True
        rendered = push_texts.render(text_id, minutes=str(minutes))
        return self.send(push_texts.user_send_argv(rendered, sender=self.settings.name, timeout=review.user_send_seconds())) == 0

    def _cross(self, fault: FaultState, healthy: bool, alert: int, kind: str) -> None:
        """Send one alert when a fault passes the wait; the end of the fault clears it and sends nothing."""
        now = self.clock()
        if healthy:
            if fault['bad_since'] is not None:
                self.out(f'{kind}: up again after {round((now - fault["bad_since"]) / 60)} min')
            fault.update(_fresh_fault())
            return
        if fault['bad_since'] is None:
            fault['bad_since'] = now
            self.out(f'{kind}: down; alert after {round(self.settings.alert_wait_seconds / 60)} min')
        if not fault['alerted'] and now - fault['bad_since'] >= self.settings.alert_wait_seconds:
            minutes = round((now - fault['bad_since']) / 60)
            if self._push(alert, f'second_door.{kind}_down', minutes):
                fault['alerted'] = True
                self.out(f'{kind}: down for {minutes} min; alert sent')

    def watch(self) -> None:
        state = self._read_state()
        self._cross(state['tailscale'], self._tailscale_up(), TAILSCALE_ALERT, 'tailscale')
        self._cross(state['door'], self._tunnel_settled(), DOOR_ALERT, 'door')
        if self.clock() - state['update_checked'] >= self.settings.update_check_interval_seconds:
            try:
                relay = self.relay()
            except DoorFailed as failure:
                self.out(failure.line)
            else:
                self.out(self.update_line(relay) if relay.state == 'running' else self._relay_line(relay))
                state['update_checked'] = self.clock()
        self.paths.state.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(self.paths.state, json.dumps(state, sort_keys=True) + '\n')


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Turn the second door on or off, show it, or watch it.')
    _ = parser.add_argument('command', choices=('on', 'off', 'status', 'watch'))
    command = cast(str, parser.parse_args(arguments).command)
    settings = Settings.read()
    door = Door(settings, Paths.home(Path.home(), settings),
                AwsCli(settings.profile, settings.region, settings.aws_timeout_seconds))
    try:
        getattr(door, command)()
    except DoorFailed as failure:
        print(failure.line, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
