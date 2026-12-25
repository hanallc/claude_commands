"""Test terminal encryption and administrator subprocess boundaries without network calls."""
from __future__ import annotations

from collections.abc import Sequence
from configparser import ConfigParser
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from typing import cast, final, override
from unittest import mock

from scripts.lint.memory_test_support import write_config_fixture
from scripts.aws_target import admin_secrets, box, deploy
from scripts.lib import conf


VALUES = admin_secrets.AdminCredentials('test-admin-id', 'test-admin-secret', 'test-client-id', 'test-client-secret')


@final
class AdminSecretTests(unittest.TestCase):
    def __init__(self, methodName: str = 'runTest') -> None:
        super().__init__(methodName)
        self.root = Path()
        self.home = Path()
        self.path = Path()
        self.settings = Path()
        self.credentials = Path()

    @override
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / 'gpg'
        self.home.mkdir(mode=0o700)
        self.path = self.root / 'private/admin.gpg'
        self.settings = self.root / 'aws_target.conf'
        self.credentials = self.root / 'credentials'
        _ = self.credentials.write_text('[build-scaler]\naws_access_key_id=scaler-id\naws_secret_access_key=scaler-secret\n')
        self.credentials.chmod(0o600)
        _ = write_config_fixture(self.settings,
            f'admin_secret_file={self.path}\ndeployment_profile=build-admin\n'
            + f'deployment_price_file={self.root / "price"}\n'
            + '# range: 0.001..\naws_timeout_s=30\n')
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {'GNUPGHOME': str(self.home),
            'AWS_SHARED_CREDENTIALS_FILE': str(self.credentials), 'AWS_SESSION_TOKEN': '', 'AWS_SECURITY_TOKEN': ''})))

    def save(self) -> None:
        self.path.parent.mkdir(mode=0o700)
        _ = self.path.write_bytes(admin_secrets.crypt(json.dumps(asdict(VALUES)).encode(), 'test-passphrase', encrypt=True))
        self.path.chmod(0o600)

    def test_credentials_file_uses_configuration_without_an_environment_override(self) -> None:
        path = self.root / 'cloud_gate.conf'
        _ = path.write_text('credential_file=~/private-scaler\n')
        with mock.patch.dict(os.environ, {'CONF_DIR': str(self.root), 'HOME': str(self.root)}):
            _ = os.environ.pop('AWS_SHARED_CREDENTIALS_FILE', None)
            expected = Path(conf.read(path).text('credential_file')).expanduser()
            self.assertEqual(admin_secrets.credentials_file(), expected)
            self.assertTrue(expected.is_relative_to(self.root))
            os.environ['AWS_SHARED_CREDENTIALS_FILE'] = ''
            self.assertEqual(admin_secrets.credentials_file(), expected)

    def test_credentials_file_environment_override_wins_without_reading_configuration(self) -> None:
        value = '~/override-scaler'
        with (mock.patch.dict(os.environ, {'AWS_SHARED_CREDENTIALS_FILE': value, 'HOME': str(self.root)}),
              mock.patch.object(conf, 'read_or_repository', side_effect=AssertionError('The override must win'))):
            self.assertEqual(admin_secrets.credentials_file(), Path(value).expanduser())

    def test_symmetric_round_trip_uses_the_supplied_passphrase_without_agent_cache(self) -> None:
        self.save()
        ciphertext = self.path.read_bytes()
        for value in VALUES.secret_values():
            self.assertNotIn(value.encode(), ciphertext)
        self.assertEqual(admin_secrets.AdminCredentials.decode(admin_secrets.crypt(ciphertext, 'test-passphrase', encrypt=False)), VALUES)
        output, errors = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            with self.assertRaisesRegex(admin_secrets.SecretsRefused, 'decryption failed'):
                _ = admin_secrets.crypt(ciphertext, 'wrong-passphrase', encrypt=False)
        self.assertEqual(output.getvalue() + errors.getvalue(), '')

    def test_missing_terminal_refuses_without_using_stdin_or_gpg(self) -> None:
        self.save()
        with mock.patch.object(os, 'open', side_effect=OSError), \
             mock.patch.object(subprocess, 'run') as command:
            with self.assertRaisesRegex(admin_secrets.SecretsRefused, 'run deploy.py in a terminal'):
                _ = admin_secrets.AdminSecretSession(self.settings).get()
            command.assert_not_called()

    def test_one_prompt_serves_the_price_and_tailscale_stages_without_a_profile(self) -> None:
        self.save()
        calls: list[list[str]] = []
        def execute(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
                    check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            self.assertTrue(capture_output and text)
            self.assertGreater(timeout, 0)
            self.assertFalse(check)
            self.assertIsNotNone(env)
            if env is None:
                self.fail('administrator subprocess has no credentials')
            self.assertEqual(env['AWS_ACCESS_KEY_ID'], VALUES.aws_access_key_id)
            self.assertEqual(env['AWS_SECRET_ACCESS_KEY'], VALUES.aws_secret_access_key)
            self.assertEqual(env['AWS_CONFIG_FILE'], '/dev/null')
            self.assertEqual(env['AWS_PAGER'], '')
            self.assertNotIn('--profile', arguments)
            self.assertNotIn(VALUES.aws_secret_access_key, arguments)
            calls.append(list(arguments))
            return subprocess.CompletedProcess(arguments, 0, '{"SpotPriceHistory":[{"SpotPrice":"0.1"}]}', '')
        subject = deploy.Deployment(self.settings, self.root / 'state', self.root / 'bundle', execute=execute)
        requests: list[str] = []
        def transport(method: str, endpoint: str, body: bytes, headers: dict[str, str], timeout: float) -> box.PolicyReply:
            self.assertGreater(timeout, 0)
            self.assertTrue(method and headers)
            requests.append(endpoint)
            if endpoint == 'oauth/token':
                self.assertIn(VALUES.tailscale_client_secret.encode(), body)
                return box.PolicyReply({'access_token': 'test-token'})
            return box.PolicyReply({})
        output, errors = StringIO(), StringIO()
        with mock.patch.object(admin_secrets, 'read_hidden', return_value='test-passphrase') as prompt, \
             redirect_stdout(output), redirect_stderr(errors):
            _ = subject.admin.executor(execute)(['aws', 'ec2', 'describe-spot-price-history'], capture_output=True, text=True, timeout=1, check=False)
            _ = box.Tailnet(self.settings, subject.admin, transport).call('GET', 'acl')
            _ = subject.admin.executor(execute)(['aws', 'ec2', 'describe-spot-price-history'], capture_output=True, text=True, timeout=1, check=False)
            prompt.assert_called_once()
        self.assertEqual(len(calls), 2)
        self.assertEqual(requests, ['oauth/token', 'tailnet/-/acl'])
        for value in VALUES.secret_values():
            self.assertNotIn(value, output.getvalue() + errors.getvalue())
            for path in self.root.rglob('*'):
                if path.is_file():
                    self.assertNotIn(value.encode(), path.read_bytes())

    def test_plain_admin_or_oauth_refuses_before_a_prompt_or_aws_request(self) -> None:
        for name in ('profile', 'oauth'):
            with self.subTest(source=name):
                if name == 'profile':
                    _ = self.credentials.write_text('[build-admin]\naws_access_key_id=import-id\naws_secret_access_key=import-secret\n')
                else:
                    _ = self.credentials.write_text('')
                    self.path.parent.mkdir(exist_ok=True)
                    _ = (self.path.parent / 'tailscale-oauth').write_text('{}')
                with mock.patch.object(admin_secrets, 'read_hidden') as prompt:
                    with self.assertRaisesRegex(admin_secrets.SecretsRefused, 'deploy.py secrets'):
                        _ = deploy.Deployment(self.settings, self.root / 'state', self.root / 'bundle').gate_up(approve_resources=True)
                    prompt.assert_not_called()

    def test_secrets_import_removes_only_admin_and_keeps_scaler_after_encryption(self) -> None:
        _ = self.credentials.write_text('[build-admin]\naws_access_key_id=test-admin-id\naws_secret_access_key=test-admin-secret\n'
                                       + '[build-scaler]\naws_access_key_id=scaler-id\naws_secret_access_key=scaler-secret\n')
        output, errors = StringIO(), StringIO()
        descriptor = os.open('/dev/null', os.O_RDONLY)
        with mock.patch.object(admin_secrets, 'terminal', return_value=descriptor), \
             mock.patch.object(admin_secrets, 'read_hidden', side_effect=['', '', 'test-client-id', 'test-client-secret', 'test-passphrase', 'test-passphrase']), \
             redirect_stdout(output), redirect_stderr(errors):
            admin_secrets.configure(self.settings)
        profiles = ConfigParser()
        _ = profiles.read(self.credentials)
        self.assertEqual(profiles.sections(), ['build-scaler'])
        self.assertEqual(profiles.get('build-scaler', 'aws_secret_access_key'), 'scaler-secret')
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.credentials.stat().st_mode & 0o777, 0o600)
        self.assertEqual(admin_secrets.AdminCredentials.decode(admin_secrets.crypt(self.path.read_bytes(), 'test-passphrase', encrypt=False)), VALUES)
        for value in VALUES.secret_values():
            self.assertNotIn(value, output.getvalue() + errors.getvalue())

    def test_secret_replacement_keeps_the_other_encrypted_values(self) -> None:
        self.save()
        descriptor = os.open('/dev/null', os.O_RDONLY)
        with mock.patch.object(admin_secrets, 'terminal', return_value=descriptor), \
             mock.patch.object(admin_secrets, 'read_hidden', side_effect=['test-passphrase', '', '', '', 'replacement-client-secret', 'new-passphrase', 'new-passphrase']), \
             redirect_stdout(StringIO()):
            admin_secrets.configure(self.settings)
        values = admin_secrets.AdminCredentials.decode(admin_secrets.crypt(self.path.read_bytes(), 'new-passphrase', encrypt=False))
        self.assertEqual(values.aws_access_key_id, VALUES.aws_access_key_id)
        self.assertEqual(values.aws_secret_access_key, VALUES.aws_secret_access_key)
        self.assertEqual(values.tailscale_client_id, VALUES.tailscale_client_id)
        self.assertEqual(values.tailscale_client_secret, 'replacement-client-secret')

    def test_admin_timeout_keeps_its_type_without_command_output_or_credentials(self) -> None:
        self.save()
        session = admin_secrets.AdminSecretSession(self.settings)
        def execute(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
                    check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            self.assertTrue(capture_output and text)
            self.assertFalse(check)
            self.assertIsNotNone(env)
            raise subprocess.TimeoutExpired(arguments, timeout, output=VALUES.aws_secret_access_key,
                                            stderr=VALUES.tailscale_client_secret)
        with mock.patch.object(admin_secrets, 'read_hidden', return_value='test-passphrase'):
            with self.assertRaises(subprocess.TimeoutExpired) as failure:
                _ = session.executor(execute)(['aws', '--profile', 'build-admin'], capture_output=True,
                                             text=True, timeout=1, check=False)
        self.assertIsNone(cast(object, failure.exception.output))
        self.assertIsNone(failure.exception.stderr)
        self.assertEqual(cast(object, failure.exception.cmd), 'administrator AWS command')

    def test_redaction_removes_credential_fields_without_loaded_credentials(self) -> None:
        session = admin_secrets.AdminSecretSession(self.settings)
        for field in ('AWS_SECRET_ACCESS_KEY=', 'SecretAccessKey: ', 'secret access key: ',
                      'AWS_SESSION_TOKEN=', 'SessionToken: ', 'security_token=',
                      'X-Amz-Security-Token: ', 'Authorization: ', 'Signature=', 'Credential=',
                      'X-Amz-Credential=', 'X-Amz-Signature=', '"SecretAccessKey": '):
            with self.subTest(field=field):
                message = 'AccessDenied: ' + field + 'fixture-secret\nfixture-secret-tail'
                redacted = session.redact(message)
                self.assertEqual(redacted, 'AccessDenied: ' + field + '[redacted]')
                self.assertEqual(session.redact(redacted), redacted)

    def test_redaction_hides_the_value_of_a_secret(self) -> None:
        plain = ("'X-Trace: Bearer {}' url", 'MY_TOKEN={}; run', '--password {} run', '--api-key={} run',
                 'sk-{} run', 'ghp_{} run', 'gho_{} run', 'github_pat_{} run', 'xoxb-{} run', "'X-Api-Key:\n{}' url",
                 "'Api-Key: {}' url", '-H api-key:{} url', '--header api-key:{} url', 'Cookie: {}\nnext',
                 'token count is 5', 'grep password= file', 'curl -b jar.txt url', 'rg "Set-Cookie:" src', 'a basic test',
                 'git commit -m "Add basic HTTP server"', 'rg "token:" src; echo "ok"',
                 'ExpiredToken: The security token is old', '(InvalidClientTokenId) when calling')
        for text, value in (*((text, 'made-up') for text in plain), ('Bearer {} url', 'token-1'), ('Basic {} url', 'bWFkZQ=='),
                            ('--token {} run', '123456 789012'), ('xoxb-{} run', '123456789012-123456789013-abcdEFGHmade-up'),
                            ('"Set-Cookie: {}\nnext', 'a=\'1\'; b=2" url'), ('Cookie:{}', '"a=1" url'), ('curl -b {} url', "'a=1; b=2'")):
            with self.subTest(text=text):
                hidden = text.format('[redacted]')
                self.assertEqual(admin_secrets.redact(text.format(value)), hidden)
                self.assertEqual(admin_secrets.redact(hidden), hidden)

    def test_repeated_redaction_preserves_reports_after_credential_markers(self) -> None:
        session = admin_secrets.AdminSecretSession(self.settings)
        for field in ('AWS_SESSION_TOKEN=', 'AWS_SESSION_TOKEN= ', 'X-Amz-Security-Token: '):
            with self.subTest(field=field):
                redacted = session.redact('AccessDenied: ' + field + 'fixture-token')
                report = redacted + '\nFoundation: CREATE_FAILED\nstack status: CREATE_FAILED'
                self.assertEqual(session.redact(report), report)
                self.assertEqual(session.redact(session.redact(report)), report)

    def test_redaction_is_idempotent_for_identifiers_and_known_credentials(self) -> None:
        session = admin_secrets.AdminSecretSession(self.settings)
        session.credentials = VALUES
        for message in ('test-admin-secret', '123456\n789012', 'AKIAIOSFODNN\n7EXAMPLE',
                        'arn:aws:iam::123456\n789012:user/fixture', 'i-0123456789abcdef0'):
            with self.subTest(message=message):
                redacted = session.redact(message)
                self.assertEqual(session.redact(redacted), redacted)

    def test_redaction_keeps_known_credentials_hidden_beside_credential_fields(self) -> None:
        session = admin_secrets.AdminSecretSession(self.settings)
        session.credentials = VALUES
        self.assertEqual(session.redact('AccessDenied: test-admin-secret AWS_SESSION_TOKEN=fixture-token'),
                         'AccessDenied: [redacted] AWS_SESSION_TOKEN=[redacted]')

    def test_admin_errors_redact_values_and_reject_inherited_session_tokens(self) -> None:
        self.save()
        session = admin_secrets.AdminSecretSession(self.settings)
        def execute(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
                    check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            self.assertTrue(capture_output and text and timeout > 0)
            self.assertFalse(check)
            self.assertIsNotNone(env)
            return subprocess.CompletedProcess(arguments, 1, '', VALUES.aws_secret_access_key)
        with mock.patch.object(admin_secrets, 'read_hidden', return_value='test-passphrase'):
            result = session.executor(execute)(['aws', '--profile', 'build-admin'], capture_output=True, text=True, timeout=1, check=False)
            self.assertEqual(result.stderr, '[redacted]')
            with mock.patch.dict(os.environ, {'AWS_SESSION_TOKEN': 'test-session-token'}):
                with self.assertRaisesRegex(admin_secrets.SecretsRefused, 'without a session token'):
                    _ = session.environment()


if __name__ == '__main__':
    _ = unittest.main()
