"""Check the shown value and the saved keys of each control of "Machines and work" with private settings."""

from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import override
import unittest
from unittest import mock

from scripts.lib import conf
from scripts.review_links import console_tune, machine_work, machines_page
from scripts.review_links.machine_work import Kind

ON_OFF = '# one of: on, off\n'
REGISTRY = (
    'targets=claude-aws,mac,mac-linux,natedev\npinned_targets=hana-gpu\n'
    + 'kind.claude-aws=scaler\nsettings.claude-aws=cloud_gate.conf\n'
    + 'kind.natedev=local\nplatform.natedev=linux\n'
    + 'kind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n'
    + 'kind.mac-linux=ssh\nplatform.mac-linux=linux\nsettings.mac-linux=mac_linux.conf\n'
    + ON_OFF + 'enabled.cargo-aws=off\n# whole: 0..\nlanes.cargo-aws.cargo-liner=3\n'
    + '# range: 0.01..10\ncap.cargo-aws.cargo-liner=0.157\n'
    + ON_OFF + 'enabled.hana-gpu=on\n# whole: 0..\nlanes.hana-gpu.hana=4\n'
    + '# range: 0.01..5\ncap.hana-gpu.hana=0.25\n'
    + '# whole: 0..\nlanes.hana-gpu.hana.gpu_tests=6\n# range: 0.15..2\ncap.hana-gpu.hana.gpu_tests=0.25\n'
    + 'gpu_test_targets=mac natedev hana-gpu\n'
    + ON_OFF + 'enabled.natedev=on\n# whole: 0..\nlanes.natedev.claude_commands=0\n'
    + '# whole: 0..\nlanes.natedev.hana=1\n# whole: 0..\nlanes.natedev.cargo-liner=2\n'
    + '# whole: 0..\nlanes.natedev.studio=0\n# whole: 0..\nlanes.natedev.hana.gpu_tests=1\n'
    + ON_OFF + 'enabled.mac=on\n# whole: 0..5\nlanes.mac.cargo-liner=1\n# whole: 0..1\nlanes.mac.hana=1\n'
    + '# whole: 0..1\nlanes.mac.claude_commands=1\n'
    + ON_OFF + 'enabled.mac-linux=off\n# whole: 0..1\nlanes.mac-linux.claude_commands=1\n'
    + ON_OFF + 'enabled.claude-aws=on\n# whole: 0..\nlanes.claude-aws.claude_commands=10\n'
    + '# range: 0.01..10\ncap.claude-aws.claude_commands=0.80\n'
)

type Writes = list[tuple[str, str]]


class MachineWorkTests(unittest.TestCase):
    def __init__(self, methodName: str = 'runTest') -> None:
        super().__init__(methodName)
        self.folder: Path = Path()
        self.writes: Writes = []
        self.failing: bool = False

    @override
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(mock.patch.dict('os.environ', {'CONF_DIR': str(self.folder)}))
        _ = self.enterContext(mock.patch.object(console_tune, 'publish_changes', self.publish))
        _ = (self.folder / 'machines.conf').write_text('aliases=natedev mac\n')
        for stem in ('mac_test', 'mac_linux'):
            _ = (self.folder / f'{stem}.conf').write_text('offload=on\n')
        self.reset()

    def reset(self, *replacements: tuple[str, str]) -> None:
        """Write the fixture settings again, with the given lines replaced."""
        text = REGISTRY
        for old, new in replacements:
            self.assertEqual(text.count(f'{old}\n'), 1, old)
            text = text.replace(f'{old}\n', f'{new}\n')
        _ = (self.folder / 'build_targets.conf').write_text(text)
        _ = (self.folder / 'cloud_gate.conf').write_text('# range: 0.01..10\ncap.trial=1.00\n')
        self.writes.clear()
        self.failing = False

    def publish(self, document: str, changes: Sequence[console_tune.SettingChange]) -> console_tune.Saved | console_tune.SaveFailed:
        """Write all changes of one save, or none."""
        if self.failing:
            return console_tune.SaveFailed('The journal is busy.')
        path = self.folder / f'{document}.conf'
        text = path.read_text()
        for change in changes:
            self.assertEqual(text.count(f'\n{change.key}={change.old}\n'), 1, change)
            text = text.replace(f'\n{change.key}={change.old}\n', f'\n{change.key}={change.new}\n')
            self.writes.append((change.key, change.new))
        _ = path.write_text(text)
        return console_tune.Saved()

    def save(self, key: str, value: str, shown: str = '') -> console_tune.TuneOutcome:
        return machines_page.save(key, value, self.folder, shown=shown)

    def applied(self, key: str, value: str) -> bool:
        return machines_page.save_applied(key, value, self.folder)

    def work_card(self) -> str:
        return machines_page.work_card(conf.read('build_targets'), conf.read('cloud_gate'))

    def counts(self) -> dict[str, tuple[int, ...]]:
        registry = conf.read('build_targets')
        return {row.name: tuple(machine_work.count(registry, row, kind) for kind in Kind) for row in machine_work.rows(registry)}

    def assert_refused(self, outcome: console_tune.TuneOutcome, reason: str) -> None:
        assert isinstance(outcome.result, console_tune.Refused), outcome.result
        self.assertIn(reason, outcome.result.reason)
        self.assertEqual(self.writes, [])

    def test_the_table_shows_the_highest_count_of_each_kind(self) -> None:
        # The guest is off, so the Mac takes no Linux run. The Hana lane limits the GPU runs on AWS.
        self.assertEqual(self.counts(), {'natedev': (0, 2, 1), 'mac': (0, 1, 1), 'aws': (10, 4, 4)})
        self.reset(('enabled.mac-linux=off', 'enabled.mac-linux=on'), ('lanes.mac.hana=1', 'lanes.mac.hana=0'))
        self.assertEqual(self.counts()['mac'], (1, 1, 0))
        self.reset(('gpu_test_targets=mac natedev hana-gpu', 'gpu_test_targets=natedev'))
        self.assertEqual(self.counts()['mac'], (0, 1, 0))

    def test_each_control_saves_its_keys_in_file_order(self) -> None:
        for key, value, shown, live, expected in (
            ('work.natedev.linux', '2', '0', '2', [('lanes.natedev.claude_commands', '2')]),
            ('work.natedev.rust', '3', '2', '3', [('lanes.natedev.hana', '3'), ('lanes.natedev.cargo-liner', '3')]),
            ('work.natedev.gpu', '0', '1', '0', [('lanes.natedev.hana.gpu_tests', '0')]),
            ('work.mac.linux', '1', '0', '1', [('enabled.mac-linux', 'on')]),
            ('work.mac.rust', '0', '1', '0', [('lanes.mac.cargo-liner', '0'), ('lanes.mac.hana', '0')]),
            ('work.mac.gpu', '0', '1', '0', [('gpu_test_targets', 'natedev hana-gpu')]),
            ('work.aws.linux', '9', '10', '9', [('lanes.claude-aws.claude_commands', '9')]),
            ('work.aws.rust', '5', '4', '5', [('lanes.cargo-aws.cargo-liner', '5'), ('lanes.hana-gpu.hana', '5')]),
            ('work.aws.gpu', '3', '4', '3', [('lanes.hana-gpu.hana.gpu_tests', '3')]),
            ('switch.natedev', 'off', 'on', 'off', [('enabled.natedev', 'off')]),
            ('switch.mac', 'off', 'on', 'off', [('enabled.mac', 'off'), ('lanes.mac-linux.claude_commands', '0')]),
            ('switch.aws', 'off', 'on', 'off', [('enabled.hana-gpu', 'off'), ('enabled.claude-aws', 'off')]),
            ('cap.linux', '0.9', '', '0.90', [('cap.claude-aws.claude_commands', '0.9')]),
            ('cap.rust', '0.157', '', '0.157', [('cap.hana-gpu.hana', '0.157')]),
            ('cap.rust', '0.3', '', '0.30', [('cap.cargo-aws.cargo-liner', '0.3'), ('cap.hana-gpu.hana', '0.3')]),
            ('cap.gpu', '0.5', '', '0.50', [('cap.hana-gpu.hana.gpu_tests', '0.5')]),
            ('cap.trial', '1.2', '', '1.20', [('cap.trial', '1.2')]),
        ):
            with self.subTest(key=key, value=value):
                self.reset()
                self.assertFalse(self.applied(key, value))
                outcome = self.save(key, value, shown)
                self.assertIsInstance(outcome.result, console_tune.Saved)
                self.assertEqual(outcome.live, conf.UsableLiveValue(live))
                self.assertEqual(self.writes, expected)
                self.assertTrue(self.applied(key, value))
                self.assertEqual(machines_page.live_value(key), live)
                if shown:
                    self.assertIsInstance(self.save(key, value, shown).result, console_tune.SaveConflict)
                self.assertEqual(self.writes, expected)

    def test_a_count_from_zero_opens_each_repository(self) -> None:
        self.assertIsInstance(self.save('work.natedev.rust', '0', '2').result, console_tune.Saved)
        self.writes.clear()
        self.assertIsInstance(self.save('work.natedev.rust', '1', '0').result, console_tune.Saved)
        self.assertEqual(self.writes, [(f'lanes.natedev.{name}', '1') for name in ('hana', 'cargo-liner', 'studio')])

    def test_the_mac_switch_keeps_the_linux_count(self) -> None:
        for guest, count in (('on', 1), ('off', 0)):
            with self.subTest(guest=guest):
                self.reset(('enabled.mac-linux=off', f'enabled.mac-linux={guest}'))
                self.assertEqual(self.counts()['mac'][0], count)
                self.assertIsInstance(self.save('switch.mac', 'off', 'on').result, console_tune.Saved)
                registry = conf.read('build_targets')
                self.assertEqual([registry.text(f'enabled.{name}') for name in ('mac', 'mac-linux')], ['off', 'off'])
                self.assertEqual(self.counts()['mac'][0], count)
                self.assertIsInstance(self.save('switch.mac', 'on', 'off').result, console_tune.Saved)
                registry = conf.read('build_targets')
                self.assertEqual([registry.text(f'enabled.{name}') for name in ('mac', 'mac-linux')], ['on', 'on'])
                self.assertEqual(self.counts()['mac'][0], count)

    def test_a_linux_count_opens_and_closes_the_guest(self) -> None:
        self.reset(('lanes.mac-linux.claude_commands=1', 'lanes.mac-linux.claude_commands=0'))
        self.assertIsInstance(self.save('work.mac.linux', '1', '0').result, console_tune.Saved)
        self.assertEqual(self.writes, [('enabled.mac-linux', 'on'), ('lanes.mac-linux.claude_commands', '1')])
        self.writes.clear()
        self.assertIsInstance(self.save('work.mac.linux', '0', '1').result, console_tune.Saved)
        self.assertEqual(self.writes, [('lanes.mac-linux.claude_commands', '0')])

    def test_the_mac_joins_the_gpu_targets_in_the_order_of_the_targets(self) -> None:
        self.reset(('gpu_test_targets=mac natedev hana-gpu', 'gpu_test_targets=natedev hana-gpu'))
        self.assertIsInstance(self.save('work.mac.gpu', '1', '0').result, console_tune.Saved)
        self.assertEqual(self.writes, [('gpu_test_targets', 'mac natedev hana-gpu')])

    def test_a_refused_value_writes_nothing(self) -> None:
        for replacement, key, value, shown, reason in (
            # The cargo-liner lane accepts 2 and comes first. The hana lane refuses it.
            ((), 'work.mac.rust', '2', '1', 'outside range 0..1'),
            ((), 'work.mac.gpu', '2', '1', 'Enter 0 or 1.'),
            ((('lanes.mac.hana=1', 'lanes.mac.hana=0'),), 'work.mac.gpu', '1', '0', 'Set Rust on Mac to 1 first.'),
            ((('gpu_test_targets=mac natedev hana-gpu', 'gpu_test_targets=mac'),), 'work.mac.gpu', '0', '1',
             'Keep one machine for GPU runs.'),
            ((), 'work.aws.gpu', '5', '4', 'Set Rust on AWS to 5 first.'),
            ((), 'work.natedev.rust', '-1', '2', 'nonnegative whole number'),
            ((), 'work.natedev.rust', '3', '', 'nonnegative whole number'),
            ((('enabled.natedev=on', 'enabled.natedev=on\nenabled.natedev.mac=off'),), 'switch.natedev', 'off', 'on', 'host override'),
            ((), 'switch.natedev', '0', 'on', 'expected on or off'),
            # One of the two Rust caps accepts 6.
            ((), 'cap.rust', '6', '', 'outside range 0.01..5'),
            ((), 'cap.gpu', '0.14', '', 'outside range 0.15..2'),
            ((), 'cap.trial', 'one', '', 'Enter a decimal price cap.'),
            ((), 'cap.other', '1', '', machine_work.NO_SETTING),
            ((), 'work.aws.other', '1', '0', machine_work.NO_SETTING),
            ((), 'switch.mac-linux', 'on', 'off', machine_work.NO_SETTING),
        ):
            with self.subTest(key=key, value=value):
                self.reset(*replacement)
                self.assertFalse(self.applied(key, value))
                self.assert_refused(self.save(key, value, shown), reason)

    def test_an_older_shown_value_is_a_conflict(self) -> None:
        for key, value, shown, live in (('work.aws.rust', '6', '5', '4'), ('switch.aws', 'off', 'off', 'on')):
            with self.subTest(key=key):
                outcome = self.save(key, value, shown)
                self.assertEqual(outcome.result, console_tune.SaveConflict(console_tune.CHANGED_LIMIT))
                self.assertEqual(outcome.live, conf.UsableLiveValue(live))
                self.assertEqual(self.writes, [])

    def test_a_failed_save_changes_no_key_and_a_repeat_saves_all(self) -> None:
        for key, value, shown, live, expected in (
            ('work.aws.rust', '6', '4', '4', [('lanes.cargo-aws.cargo-liner', '6'), ('lanes.hana-gpu.hana', '6')]),
            ('switch.aws', 'off', 'on', 'on', [('enabled.hana-gpu', 'off'), ('enabled.claude-aws', 'off')]),
            ('cap.rust', '0.4', '', '0.25', [('cap.cargo-aws.cargo-liner', '0.4'), ('cap.hana-gpu.hana', '0.4')]),
        ):
            with self.subTest(key=key):
                self.reset()
                self.failing = True
                outcome = self.save(key, value, shown)
                self.assertEqual(outcome.result, console_tune.SaveFailed('The journal is busy.'))
                self.assertEqual(outcome.live, conf.UsableLiveValue(live))
                self.assertFalse(self.applied(key, value))
                self.failing = False
                self.assertIsInstance(self.save(key, value, shown).result, console_tune.Saved)
                self.assertEqual(self.writes, expected)
                self.assertTrue(self.applied(key, value))

    def test_a_save_keeps_the_settings_of_each_other_control(self) -> None:
        path = self.folder / 'build_targets.conf'
        for key, value, shown in (('work.aws.rust', '5', '4'), ('work.aws.gpu', '3', '4'), ('switch.aws', 'off', 'on'),
                                  ('cap.linux', '0.9', ''), ('cap.gpu', '0.5', ''), ('cap.trial', '1.2', '')):
            with self.subTest(key=key):
                self.reset()
                before = path.read_text()
                self.assertIsInstance(self.save(key, value, shown).result, console_tune.Saved)
                written = {name for name, _ in self.writes}
                kept = [[line for line in text.splitlines() if line.partition('=')[0] not in written]
                        for text in (before, path.read_text())]
                self.assertEqual(kept[0], kept[1])
                self.assertIn('cap.cargo-aws.cargo-liner=0.157', kept[1])

    def test_the_aws_switch_is_on_when_one_target_is_on(self) -> None:
        hana_off, linux_off = ('enabled.hana-gpu=on', 'enabled.hana-gpu=off'), ('enabled.claude-aws=on', 'enabled.claude-aws=off')
        for replacements, live in (((), 'on'), ((hana_off,), 'on'), ((linux_off,), 'on'), ((hana_off, linux_off), 'off')):
            with self.subTest(replacements=replacements):
                self.reset(*replacements)
                self.assertEqual(machines_page.live_value('switch.aws'), live)

    def test_a_second_mac_gets_its_own_row(self) -> None:
        self.reset(('targets=claude-aws,mac,mac-linux,natedev', 'targets=claude-aws,mac,max,mac-linux,natedev'))
        with (self.folder / 'build_targets.conf').open('a') as registry_file:
            _ = registry_file.write('kind.max=ssh\nplatform.max=macos\nsettings.max=mac_max.conf\n'
                                    + 'label.mac=M2\nlabel.max=M5\n'
                                    + ON_OFF + 'enabled.max=off\n# whole: 0..1\nlanes.max.hana=1\n')
        for stem, line in (('mac_test', 'host=first'), ('mac_max', 'host=second'), ('mac_linux', 'ssh.hops=second guest')):
            _ = (self.folder / f'{stem}.conf').write_text(f'{line}\n')
        self.assertEqual(console_tune.build_setting_value(conf.read('build_targets'), 'lanes.max.hana'), '1')
        rows = machine_work.rows(conf.read('build_targets'))
        self.assertEqual([(row.name, row.label, row.guest) for row in rows],
                         [('natedev', 'natedev', ''), ('mac', 'M2', ''), ('max', 'M5', 'mac-linux'), ('aws', 'AWS', '')])
        self.assertEqual([machines_page.live_value(f'switch.{name}') for name in ('mac', 'max')], ['on', 'off'])
        self.assertEqual(self.counts()['max'], (1, 1, 0))
        # A Mac without a guest shows 0 and has no control.
        self.assertEqual((self.counts()['mac'][0], rows[1].keys[Kind.LINUX]), (0, ()))
        self.assertIsInstance(self.save('work.max.gpu', '1', '0').result, console_tune.Saved)
        self.assertEqual(self.writes, [('gpu_test_targets', 'mac max natedev hana-gpu')])

    def test_the_note_names_each_mac_with_a_lane_for_our_own_scripts(self) -> None:
        note = '<p class="note">The tests of our own scripts on the M2 have no count here.</p>'
        for count, notes in ((1, 1), (0, 0)):
            with self.subTest(count=count):
                self.reset(('lanes.mac.claude_commands=1', f'lanes.mac.claude_commands={count}'),
                           ('targets=claude-aws,mac,mac-linux,natedev', 'label.mac=M2\ntargets=claude-aws,mac,mac-linux,natedev'))
                card = self.work_card()
                self.assertEqual(card.count(note), notes)
                self.assertEqual(card.count('have no count here.'), notes)

    def test_the_aws_switch_keeps_each_count_and_cap(self) -> None:
        self.reset(('lanes.cargo-aws.cargo-liner=3', 'lanes.cargo-aws.cargo-liner=0'),
                   ('lanes.hana-gpu.hana.gpu_tests=6', 'lanes.hana-gpu.hana.gpu_tests=0'))
        path = self.folder / 'build_targets.conf'

        def places() -> list[str]:
            return [line for line in path.read_text().splitlines() if line.startswith(('lanes.', 'cap.'))]

        before = places()
        self.assertEqual(self.counts()['aws'], (10, 4, 0))
        self.assertIn('data-lane="work.aws.gpu" data-shown="0"', self.work_card())
        for value, shown in (('off', 'on'), ('on', 'off')):
            self.assertIsInstance(self.save('switch.aws', value, shown).result, console_tune.Saved)
            self.assertEqual(places(), before)
            self.assertEqual(self.counts()['aws'], (10, 4, 0))
        self.assertEqual(self.writes, [
            ('enabled.hana-gpu', 'off'), ('enabled.claude-aws', 'off'),
            ('enabled.cargo-aws', 'on'), ('enabled.hana-gpu', 'on'), ('enabled.claude-aws', 'on')])

    def test_the_note_names_the_repositories_that_a_new_aws_rust_count_changes(self) -> None:
        for cargo, hana, names, written in (
            ('0', '4', 'hana', ['hana-gpu.hana']),
            ('3', '4', 'cargo-liner and hana', ['cargo-aws.cargo-liner', 'hana-gpu.hana']),
            ('0', '0', 'cargo-liner and hana', ['cargo-aws.cargo-liner', 'hana-gpu.hana']),
        ):
            with self.subTest(cargo=cargo, hana=hana):
                self.reset(('lanes.cargo-aws.cargo-liner=3', f'lanes.cargo-aws.cargo-liner={cargo}'),
                           ('lanes.hana-gpu.hana=4', f'lanes.hana-gpu.hana={hana}'))
                self.assertIn(f'<p class="note" data-rust-repositories>The Rust count on AWS is for {names}.</p>', self.work_card())
                self.assertIsInstance(self.save('work.aws.rust', '5', hana).result, console_tune.Saved)
                self.assertEqual(self.writes, [(f'lanes.{name}', '5') for name in written])

    def test_the_gpu_permission_note_follows_the_pinned_targets(self) -> None:
        note = '<p class="note">GPU tests on AWS also need the permission of a producer.</p>'
        for pinned, notes in (('hana-gpu', 1), ('claude-aws', 0), ('', 0)):
            with self.subTest(pinned=pinned):
                self.reset(('pinned_targets=hana-gpu', f'pinned_targets={pinned}'))
                self.assertEqual(self.work_card().count(note), notes)

    def test_the_cap_shows_two_decimal_places_unless_it_needs_more(self) -> None:
        for cap, shown in (('0.4', '0.40'), ('0.157', '0.157')):
            with self.subTest(cap=cap):
                self.assertEqual(f'{machine_work.shown_cap(Decimal(cap)):f}', shown)


if __name__ == '__main__':
    _ = unittest.main()
