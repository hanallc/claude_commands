"""Test delivery of AWS page read notices."""
import os
from pathlib import Path
import subprocess
import tempfile
from typing import cast
import unittest
from unittest import mock

from scripts.alerts import aws_reads, switch
from scripts.message import send_budget


class AwsReadNoticeTests(unittest.TestCase):
    def test_sender_uses_the_registered_switch_and_bob(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        switch_config = directory / f'{switch.FILE}.conf'
        result = subprocess.CompletedProcess(['send.py'], 1, 'QUEUED: fixture\n', '')
        with (mock.patch.dict(os.environ, {'CONF_DIR': str(directory)}),
              mock.patch.object(send_budget, 'seconds', return_value=30.0),
              mock.patch.object(subprocess, 'run', return_value=result) as run):
            _ = switch_config.write_text(f'{switch.KEY}=68\n')
            self.assertTrue(aws_reads.send_notice('fixture-key', 'Read failed.', 5))
            run.assert_called_once()
            command = cast(list[str], run.call_args.args[0])
            self.assertIn('--once-per-key', command)
            self.assertEqual(command[command.index('--key') + 1], 'fixture-key')
            self.assertEqual(command[command.index('--to') + 1], 'bob')

            run.reset_mock()
            _ = switch_config.write_text(f'{switch.KEY}=69\n')
            self.assertTrue(aws_reads.send_notice('fixture-key', 'Read failed.', 5))
            run.assert_not_called()

    def test_retry_preserves_the_delivery_key_and_requires_a_good_read_to_clear(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        name = 'Spot price read in us-east-1'
        deliveries: list[tuple[str, str]] = []

        def send(key: str, message: str, _timeout: float) -> bool:
            deliveries.append((key, message))
            return len(deliveries) > 1

        with mock.patch.object(aws_reads, 'send_notice', side_effect=send):
            aws_reads.update(directory, {name: 'timeout'}, 5)
            aws_reads.update(directory, {}, 5)
            aws_reads.update(directory, {name: 'missing permission'}, 5)
            self.assertEqual(len(deliveries), 2)
            self.assertEqual(deliveries[0], deliveries[1])
            aws_reads.update(directory, {name: None}, 5)
        self.assertEqual(deliveries[2:], [(deliveries[0][0] + ':clear', f'{name} works again.')])
