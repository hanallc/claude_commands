"""Exercise the shell poll with private credentials and a fake S3 endpoint."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.waiter_memory_test_support import assert_shell_samples, shell_own_memory


class GatePollTests(unittest.TestCase):
    def test_gate_poll_calls_steps_on_artifact_changes_and_checks(self) -> None:
        for code in (10, 11, 12):
            with self.subTest(code=code), TemporaryDirectory() as folder:
                self.run_poll(Path(folder), code)

    def run_poll(self, root: Path, code: int) -> None:
        programs = root / 'bin'
        programs.mkdir()
        script = root / 'aws_target' / 'gate_poll.sh'
        script.parent.mkdir()
        _ = shutil.copyfile(Path(__file__).with_name(script.name), script)
        library = root / 'lib'
        library.mkdir()

        def install(path: Path, text: str) -> None:
            _ = path.write_text('#!/bin/sh\nset -eu\n' + text)
            path.chmod(0o700)

        _ = (root / 'tick').write_text('0\n')
        _ = (root / 'credentials').write_text('\n'.join((
            '[other]', 'aws_access_key_id = unused', 'aws_secret_access_key = unused',
            '[build-scaler]', 'aws_access_key_id = FIXTUREACCESS', 'aws_secret_access_key = FIXTURE+/SECRET=',
            'aws_session_token = FIXTURE+/TOKEN=' if code != 12 else '',
        )))
        install(library / 'py', r'''
action=$2
test "$3" = "$POLL_FIXTURE/attempt"
test "$4" = --directory
test "$5" = "$POLL_FIXTURE/ledger"
if [ "$action" = --poll-config ]; then
    printf '2 10 3 fixture-bucket us-east-2 artifacts/attempt/ 10\n'
    printf 'config\n' >> "$POLL_FIXTURE/config-calls"
    exit 0
fi
test "$action" = --step
read -r now < "$POLL_FIXTURE/tick"
printf '%s\n' "$now" >> "$POLL_FIXTURE/steps"
if [ "$now" -ge "$POLL_END" ]; then
    exit "$POLL_EXIT"
fi
if [ "$now" -lt 10 ]; then
    printf '10\n'
else
    printf '20\n'
fi
''')
        install(programs / 'date', 'cat "$POLL_FIXTURE/tick"\n')
        install(programs / 'sleep', r'''
test "$1" = 2
''' + shell_own_memory('$PPID') + r''' >> "$POLL_FIXTURE/memory"
read -r now < "$POLL_FIXTURE/tick"
printf '%s\n' "$((now + 2))" > "$POLL_FIXTURE/tick"
''')
        install(programs / 'curl', r'''
printf '%s\n' "$@" >> "$POLL_FIXTURE/curl-argv"
env >> "$POLL_FIXTURE/curl-env"
config=$(cat)
case "$config" in
    *'url = "https://fixture-bucket.s3.us-east-2.amazonaws.com/"'*'user = "FIXTUREACCESS:FIXTURE+/SECRET="'*) ;;
    *) exit 1 ;;
esac
case "$POLL_EXIT:$config" in
    12:*x-amz-security-token*) exit 1 ;;
    12:*) ;;
    *'header = "x-amz-security-token: FIXTURE+/TOKEN="'*) ;;
    *) exit 1 ;;
esac
printf 'stdin\n' >> "$POLL_FIXTURE/credentials-seen"
read -r now < "$POLL_FIXTURE/tick"
printf '<ListBucketResult>'
log=first
if [ "$now" -ge 6 ]; then log=second; fi
printf '<Contents><Key>artifacts/attempt/gate.log</Key><ETag>"%s"</ETag></Contents>' "$log"
if [ "$now" -ge "$POLL_END" ]; then
    case "$POLL_EXIT" in
        10) key=result.json ;;
        11) key=boot-error.json ;;
        *) key= ;;
    esac
    if [ -n "$key" ]; then
        printf '<Contents><Key>artifacts/attempt/%s</Key><ETag>"verdict"</ETag></Contents>' "$key"
    fi
fi
printf '</ListBucketResult>'
''')
        end = 20 if code == 12 else 14
        environment = {'PATH': str(programs) + os.pathsep + os.environ['PATH'], 'HOME': str(root),
                       'AWS_SHARED_CREDENTIALS_FILE': str(root / 'credentials'), 'POLL_FIXTURE': str(root),
                       'POLL_END': str(end), 'POLL_EXIT': str(code)}
        busybox = shutil.which('busybox')
        shell = [busybox, 'sh'] if busybox else ['/bin/sh']
        result = subprocess.run([*shell, str(script), str(root / 'attempt'), '--directory', str(root / 'ledger')],
                                env=environment, capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertEqual((root / 'config-calls').read_text().splitlines(), ['config'])
        self.assertEqual((root / 'steps').read_text().splitlines(), ['0', '6', '10', str(end)])
        self.assertEqual((root / 'credentials-seen').read_text().splitlines(), ['stdin'] * (end // 2 + 1))
        arguments = (root / 'curl-argv').read_text()
        self.assertIn('--aws-sigv4\naws:amz:us-east-2:s3\n', arguments)
        self.assertIn('prefix=artifacts/attempt/\n', arguments)
        exposed = arguments + (root / 'curl-env').read_text() + result.stdout + result.stderr
        for secret in ('FIXTUREACCESS', 'FIXTURE+/SECRET=', 'FIXTURE+/TOKEN='):
            self.assertNotIn(secret, exposed)
        # The poll only waits between its steps, so it keeps to the waiter limit (List 2710).
        assert_shell_samples(self, root / 'memory', f'gate_poll.sh under {"BusyBox sh" if busybox else "/bin/sh"}')
