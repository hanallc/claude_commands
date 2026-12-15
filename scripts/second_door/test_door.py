"""Tests for door.py: the order of on and off, the console way, and the watch alerts (List 2880)."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.aws_target.aws_cli import AwsCli
from scripts.second_door import door

SETTINGS = door.Settings(name='natedev-door', sshd_unit='natedev-door-sshd.service',
                         tunnel_unit='natedev-door-tunnel.service', watch_timer='natedev-door-watch.timer',
                         folder='.config/natedev-door', state_file='.local/state/natedev-door/watch.json',
                         check_key='.ssh/natedev_door_check', region='us-east-2', profile='build-scaler', aws_timeout_seconds=30,
                         relay_wait_seconds=180, poll_seconds=5, tunnel_settle_seconds=90,
                         tunnel_settle_wait_seconds=180, alert_wait_seconds=300,
                         update_check_interval_seconds=86400, ssh_timeout_seconds=20)
NO_RIGHT = ('An error occurred (UnauthorizedOperation) when calling the StartInstances operation: '
            + 'You are not authorized to perform this operation.')


class Fake:
    """One clock, one relay and one tunnel unit; it records every command in order."""

    def __init__(self, state: str, *, refuse: bool = False, tailscale: bool = True) -> None:
        self.state: str = state
        self.refuse: bool = refuse
        self.tailscale: bool = tailscale
        self.now: float = 1000.0
        self.tunnel_started: float = 0.0
        self.commands: list[list[str]] = []
        self.sent: list[list[str]] = []

    def done(self, stdout: str = '', code: int = 0, stderr: str = '') -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], code, stdout, stderr)

    def aws(self, arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float, check: bool,
            env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        del capture_output, text, timeout, check, env
        operation = arguments[6]
        self.commands.append(['aws', operation])
        if operation == 'describe-instances':
            instance = {'InstanceId': 'i-0fixture', 'State': {'Name': self.state},
                        'NetworkInterfaces': [{'Ipv6Addresses': [{'Ipv6Address': '2600:1f16::d00r'}]}]}
            return self.done(json.dumps({'Reservations': [{'Instances': [instance]}]}))
        if self.refuse:
            return self.done(code=254, stderr=NO_RIGHT)
        self.state = 'running' if operation == 'start-instances' else 'stopped'
        return self.done('{}')

    def run(self, arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
            check: bool) -> subprocess.CompletedProcess[str]:
        del capture_output, text, timeout, check
        words = list(arguments)
        self.commands.append(words)
        if words[:2] == ['systemctl', '--user']:
            action = words[2]
            if action == 'enable' and SETTINGS.tunnel_unit in words:
                self.tunnel_started = self.now
            if action == 'disable' and SETTINGS.tunnel_unit in words:
                self.tunnel_started = 0.0
            if action == 'show':
                active = 'active' if self.tunnel_started else 'inactive'
                return self.done(f'ActiveState={active}\nExecMainStartTimestampMonotonic={int(self.tunnel_started * 1e6)}\n')
            if action == 'is-enabled':
                return self.done('enabled\n' if ['enable', '--now', SETTINGS.watch_timer] in
                                 [command[2:] for command in self.commands] else 'disabled\n')
            return self.done()
        if words[0] == 'tailscale':
            return self.done(json.dumps({'BackendState': 'Running' if self.tailscale else 'Stopped',
                                         'Self': {'Online': self.tailscale}}))
        if words[0] == 'ssh':
            return self.done('ExecMainStatus=0\nreboot: not needed\n')
        raise AssertionError(words)

    def pause(self, seconds: float) -> None:
        self.now += seconds

    def send(self, argv: list[str]) -> int:
        self.sent.append(argv)
        return 0


class DoorTests(unittest.TestCase):
    paths: door.Paths = door.Paths(Path(), Path(), Path())
    lines: list[str] = []

    @override
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = Path(folder.name)
        (home / SETTINGS.folder).mkdir(parents=True)
        self.paths = door.Paths.home(home, SETTINGS)
        self.lines = []
        allowed = mock.patch('scripts.alerts.switch.allowed', return_value=True)
        _ = allowed.start()
        self.addCleanup(allowed.stop)

    def door(self, fake: Fake) -> door.Door:
        return door.Door(SETTINGS, self.paths, AwsCli('build-scaler', 'us-east-2', 30, fake.aws), run=fake.run,
                         clock=lambda: fake.now, monotonic=lambda: fake.now, pause=fake.pause,
                         out=self.lines.append, send=fake.send)

    def bad_since(self) -> float | None:
        state = cast(door.WatchState, cast(object, json.loads(self.paths.state.read_text())))
        return state['door']['bad_since']

    def order(self, fake: Fake) -> list[str]:
        return [command[1] if command[0] == 'aws' else ' '.join(command[2:]) for command in fake.commands
                if command[0] == 'aws' and command[1] != 'describe-instances'
                or command[:2] == ['systemctl', '--user'] and command[2] in ('enable', 'disable', 'restart')]

    def test_on_starts_the_relay_first_and_the_alerts_last(self) -> None:
        fake = Fake('stopped')
        self.door(fake).on()
        self.assertEqual(self.order(fake), [
            'start-instances', f'enable --now {SETTINGS.sshd_unit} {SETTINGS.tunnel_unit}', f'restart {SETTINGS.tunnel_unit}',
            f'enable --now {SETTINGS.watch_timer}'])
        self.assertEqual(self.paths.relay_env.read_text(), 'RELAY=2600:1f16::d00r\n')
        self.assertIn('relay natedev-door: running, IPv6 2600:1f16::d00r', self.lines)
        self.assertIn('alerts: on (Tailscale down, Second door down)', self.lines)
        self.assertIn('relay updates: ExecMainStatus=0; reboot: not needed', self.lines)

    def test_on_without_the_right_names_the_console_and_changes_nothing_on_natedev(self) -> None:
        fake = Fake('stopped', refuse=True)
        with self.assertRaises(door.DoorFailed) as failure:
            self.door(fake).on()
        self.assertEqual(failure.exception.line,
                         'relay start refused: no AWS right (the budget block, or the policy is not deployed); '
                         + 'start natedev-door in the console (EC2 > Instances > natedev-door > Instance state > Start), '
                         + 'then run door.py on again')
        self.assertEqual(self.order(fake), ['start-instances'])
        self.assertFalse(self.paths.relay_env.exists())

    def test_on_after_the_console_start_does_only_the_natedev_half(self) -> None:
        fake = Fake('running', refuse=True)
        self.door(fake).on()
        self.assertNotIn('start-instances', self.order(fake))
        self.assertEqual(self.order(fake)[-1], f'enable --now {SETTINGS.watch_timer}')

    def test_off_stops_the_alerts_first_and_the_relay_last(self) -> None:
        fake = Fake('running')
        self.paths.state.parent.mkdir(parents=True)
        _ = self.paths.state.write_text('{}')
        self.door(fake).off()
        self.assertEqual(self.order(fake), [
            f'disable --now {SETTINGS.watch_timer}', f'disable --now {SETTINGS.tunnel_unit} {SETTINGS.sshd_unit}', 'stop-instances'])
        self.assertFalse(self.paths.state.exists())
        self.assertEqual(self.lines[-1], 'relay natedev-door: stopped (disk only)')

    def test_off_without_the_right_names_the_console_stop(self) -> None:
        fake = Fake('running', refuse=True)
        with self.assertRaises(door.DoorFailed) as failure:
            self.door(fake).off()
        self.assertIn('(EC2 > Instances > natedev-door > Instance state > Stop), then run door.py off again',
                      failure.exception.line)

    def test_watch_sends_one_alert_after_the_wait_and_none_when_the_fault_ends(self) -> None:
        fake = Fake('running', tailscale=False)
        fake.tunnel_started = fake.now - 600
        watch = self.door(fake)
        for _ in range(4):
            watch.watch()
            fake.now += 60
        self.assertEqual(fake.sent, [])
        for _ in range(3):
            watch.watch()
            fake.now += 60
        self.assertEqual([argv[argv.index('--text-id') + 1] for argv in fake.sent], ['second_door.tailscale_down'])
        fake.tailscale = True
        watch.watch()
        fake.tailscale = False
        for _ in range(6):
            watch.watch()
            fake.now += 60
        self.assertEqual([argv[argv.index('--text-id') + 1] for argv in fake.sent],
                         ['second_door.tailscale_down', 'second_door.tailscale_down'])

    def test_a_short_fault_sends_no_alert(self) -> None:
        fake = Fake('running')
        watch = self.door(fake)
        watch.watch()
        self.assertEqual(self.bad_since(), fake.now)
        fake.tunnel_started = fake.now
        fake.now += 120
        watch.watch()
        self.assertEqual(fake.sent, [])
        self.assertIsNone(self.bad_since())


if __name__ == '__main__':
    _ = unittest.main()
