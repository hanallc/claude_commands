"""Test delivery of AWS page read notices."""
from contextlib import redirect_stderr
from io import StringIO
import os
from pathlib import Path
import pwd
import subprocess
import tempfile
from typing import cast
import unittest
from unittest import mock

from scripts.alerts import aws_reads, switch
from scripts.lib import conf, showrunner_state
from scripts.message import send_budget
from scripts.production import duty_alert, staff


class AwsReadNoticeTests(unittest.TestCase):
    def settings(self, directory: Path) -> conf.ConfigRead:
        path = directory / 'aws_target.conf'
        _ = path.write_text('notification_recipient=aws-notices\n# whole: 1..\nnotification_timeout_s=5\n')
        return conf.read(path)

    def test_sender_uses_the_registered_switch_and_duty(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        switch_config = directory / f'{switch.FILE}.conf'
        settings = self.settings(directory)
        recipient = duty_alert.Recipient(staff.StaffId('fixture-notices'))
        result = subprocess.CompletedProcess(['send.py'], 1, 'QUEUED: fixture\n', '')
        with (mock.patch.dict(os.environ, {'CONF_DIR': str(directory)}),
              mock.patch.object(duty_alert, 'configured', return_value=recipient) as configured,
              mock.patch.object(send_budget, 'seconds', return_value=30.0),
              mock.patch.object(subprocess, 'run', return_value=result) as run):
            _ = switch_config.write_text(f'{switch.KEY}=68\n')
            self.assertTrue(aws_reads.send_notice('fixture-key', 'Read failed.', settings))
            configured.assert_called_once_with(settings, 'notification_recipient')
            run.assert_called_once()
            command = cast(list[str], run.call_args.args[0])
            self.assertIn('--once-per-key', command)
            self.assertEqual(command[command.index('--key') + 1], 'fixture-key')
            self.assertEqual(command[command.index('--to') + 1], 'staff:fixture-notices')

            run.reset_mock()
            configured.reset_mock()
            _ = switch_config.write_text(f'{switch.KEY}=69\n')
            self.assertTrue(aws_reads.send_notice('fixture-key', 'Read failed.', settings))
            configured.assert_not_called()
            run.assert_not_called()

    def test_retry_preserves_the_delivery_key_and_requires_a_good_read_to_clear(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = self.settings(directory)
        name = 'Spot price read in us-east-1'
        deliveries: list[tuple[str, str]] = []

        def send(key: str, message: str, _settings: conf.ConfigRead) -> aws_reads.NoticeResult:
            deliveries.append((key, message))
            return 'sent' if len(deliveries) > 1 else False

        with (mock.patch.dict(os.environ, {'XDG_STATE_HOME': str(directory)}),
              mock.patch.object(aws_reads, '_live_state_directory', return_value=directory)):
            aws_reads.record(directory, {name: 'timeout'})
            aws_reads.deliver(directory, settings, notice_sender=send)
            aws_reads.record(directory, {})
            aws_reads.deliver(directory, settings, notice_sender=send)
            aws_reads.record(directory, {name: 'missing permission'})
            aws_reads.deliver(directory, settings, notice_sender=send)
            self.assertEqual(len(deliveries), 2)
            self.assertEqual(deliveries[0], deliveries[1])
            aws_reads.record(directory, {name: None})
            aws_reads.deliver(directory, settings, notice_sender=send)
        self.assertEqual(deliveries[2:], [(deliveries[0][0] + ':clear', f'{name} works again.')])

    def test_a_program_on_a_list_copy_keeps_the_notice_for_the_live_publisher(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        settings = self.settings(directory)
        with (mock.patch.dict(os.environ, {'XDG_STATE_HOME': str(directory)}),
              mock.patch.object(aws_reads, '_live_state_directory', return_value=directory),
              mock.patch.object(showrunner_state, 'on_record_copy', return_value=True),
              mock.patch.object(subprocess, 'run') as run):
            aws_reads.record(directory, {'Image storage read in us-east-1': 'other'})
            saved = (directory / aws_reads.STATE_NAME).read_bytes()
            aws_reads.deliver(directory, settings, notice_sender=aws_reads.send_notice)
        run.assert_not_called()
        self.assertEqual((directory / aws_reads.STATE_NAME).read_bytes(), saved)

    def test_non_live_state_keeps_saved_notices_and_runs_no_send_command(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        directory = home / '.local/state/build-targets/aws'
        directory.mkdir(parents=True)
        settings = self.settings(directory)
        aws_reads.record(directory, {'Image storage read in us-east-1': 'other'})
        path = directory / aws_reads.STATE_NAME
        saved = path.read_bytes()
        errors = StringIO()

        with (mock.patch.dict(os.environ, {'HOME': str(home), 'BUILD_TARGETS_STATE_DIR': str(directory.parent)}),
              mock.patch.object(pwd, 'getpwuid', return_value=mock.Mock(pw_dir=str(home / 'account'))),
              mock.patch.object(subprocess, 'run') as run,
              redirect_stderr(errors)):
            aws_reads.deliver(directory, settings, notice_sender=aws_reads.send_notice)

        run.assert_not_called()
        self.assertEqual(path.read_bytes(), saved)
        self.assertEqual(errors.getvalue(), 'aws_page: skip AWS read notices for a non-live state folder\n')
