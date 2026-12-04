"""Run AWS CLI calls with one bound and one failure type."""
from __future__ import annotations

from collections.abc import Sequence
from configparser import Error as ConfigError, RawConfigParser
from dataclasses import dataclass
from datetime import UTC, datetime
import json
import locale
import os
from pathlib import Path
import re
import select
import shlex
import subprocess
import sys
from tempfile import NamedTemporaryFile
import time
from typing import Protocol, cast, final, get_args

from scripts.aws_target import ledger, paid_calls


COST_EXPLORER_READ = ('ce', 'get-cost-and-usage')


class AwsExecutor(Protocol):
    def __call__(self, arguments: Sequence[str], *, capture_output: bool, text: bool,
                 timeout: float, check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]: ...


def command_arguments(arguments: Sequence[str]) -> list[str]:
    """Give the words that execute_command runs: an aws command keeps the legacy error format."""
    if arguments and arguments[0] == 'aws':
        return [*arguments, '--cli-error-format', 'legacy']
    return list(arguments)


def aws_service_operation(arguments: Sequence[str]) -> tuple[str, str] | None:
    """Give the service and operation of an aws command; each global option before them has one value."""
    if not arguments or arguments[0] != 'aws':
        return None
    index = 1
    while index < len(arguments) and arguments[index].startswith('--'):
        index += 2
    return (arguments[index], arguments[index + 1]) if index + 1 < len(arguments) else None


_CLI_LOG = re.compile(
    r'^(?P<at>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) - (?P<thread>\S+) - '
    + r'(?P<logger>[\w.]+) - (?P<level>[A-Z]+) - (?P<message>.*)')
_REQUEST_CREATED = re.compile(
    r'^Event request-created\.(?P<service>[\w-]+)\.(?P<operation>\w+): '
    + r'calling handler <bound method UserAgentString\.rebuild_and_replace_user_agent_handler\b')
_BODY_END = re.compile(r'^(?:[0-9a-f]{64}|UNSIGNED-PAYLOAD|STREAMING-[A-Z0-9-]+)\s*$')


@final
class _S3Trace:
    def __init__(self) -> None:
        self.operations: dict[str, str] = {}
        self.continuation_lines = 0
        self.canonical_request = False
        self.traceback = False
        self.after_debug = False

    def is_debug(self, line: str) -> bool:
        log = _CLI_LOG.match(line)
        if log is None:
            if self.continuation_lines:
                self.continuation_lines -= 1
                return True
            if self.canonical_request:
                self.canonical_request = _BODY_END.match(line) is None
                return True
            if self.after_debug and line.startswith(('Traceback (most recent call last):', 'Exception Group Traceback')):
                self.traceback = True
                return True
            if self.traceback:
                if line.startswith((' ', '\t')):
                    return True
                self.traceback = False
                if re.match(r'^[\w.]+(?::|\s*$)', line):
                    return True
            if self.after_debug and line.startswith(('During handling of the above exception,',
                                                     'The above exception was the direct cause')):
                return True
            return line.startswith(('[DEBUG] [', '[TRACE] ['))

        self.traceback = False
        self.canonical_request = False
        self.continuation_lines = 0
        self.after_debug = log['level'] == 'DEBUG'
        if not self.after_debug:
            return False
        message = log['message'].rstrip('\r')
        thread = log['thread']
        if log['logger'] == 'botocore.hooks' and (event := _REQUEST_CREATED.match(message)):
            # The hook names the operation after credential calls and before the send.
            self.operations[thread] = event['operation'] if event['service'] == 's3' else ''
        if log['logger'] == 'botocore.endpoint' and message.startswith('Sending http request: '):
            if operation := self.operations.pop(thread, ''):
                at = datetime.fromisoformat(log['at']).replace(tzinfo=UTC)
                paid_calls.count_s3_request(re.sub(r'(?<!^)(?=[A-Z])', '-', operation).lower(), at.timestamp())
        self.canonical_request = message == 'CanonicalRequest:'
        self.continuation_lines = {'Response body:': 1, 'Signature:': 1, 'StringToSign:': 4}.get(message, 0)
        if message.startswith('String to sign: '):
            self.continuation_lines = 3
        return True


def _run_counted_s3(argv: list[str], *, capture_output: bool, timeout: float,
                    env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    trace = _S3Trace()
    stdout = bytearray()
    diagnostics: list[str] = []
    partial = b''
    deadline = time.monotonic() + timeout
    encoding = locale.getpreferredencoding(False)
    with subprocess.Popen(argv, stdout=subprocess.PIPE if capture_output else None, stderr=subprocess.PIPE, env=env) as child:
        assert child.stderr is not None

        def diagnostic(raw: bytes) -> None:
            line = raw.decode(encoding, errors='replace')
            if trace.is_debug(line):
                return
            line = line.replace('\r\n', '\n').replace('\r', '\n')
            if capture_output:
                diagnostics.append(line)
            else:
                print(line, file=sys.stderr, end='', flush=True)

        streams = [child.stderr] if child.stdout is None else [child.stderr, child.stdout]
        try:
            while streams:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                readable, _, _ = select.select(streams, [], [], remaining)
                if not readable:
                    raise subprocess.TimeoutExpired(argv, timeout)
                for stream in readable:
                    data = os.read(stream.fileno(), 65536)
                    if not data:
                        streams.remove(stream)
                        if stream is child.stderr and partial:
                            diagnostic(partial)
                    elif stream is child.stderr:
                        *lines, partial = (partial + data).split(b'\n')
                        for line in lines:
                            diagnostic(line + b'\n')
                    else:
                        stdout.extend(data)
            status = child.wait(timeout=max(0, deadline - time.monotonic()))
        except BaseException as error:
            child.kill()
            _ = child.wait()
            if isinstance(error, subprocess.TimeoutExpired) and capture_output:
                error.output = bytes(stdout) or None
                error.stderr = ''.join(diagnostics).encode(encoding, errors='replace') or None
            raise
    if not capture_output:
        return subprocess.CompletedProcess[str](argv, status)
    output = stdout.decode(encoding).replace('\r\n', '\n').replace('\r', '\n')
    return subprocess.CompletedProcess(argv, status, output, ''.join(diagnostics))


def _read_aws_config(name: str, env: dict[str, str]) -> RawConfigParser:
    name = re.sub(r'\$(\w+|\{[^}]+\})', lambda match: env.get(match[1].strip('{}'), match[0]), name)
    if name.startswith('~/') and 'HOME' in env:
        name = os.path.join(env['HOME'], name[2:])
    path = Path(name).expanduser()
    config = RawConfigParser()
    try:
        if path.is_file():
            _ = config.read(path)
    except (ConfigError, UnicodeError):
        raise AwsUnavailable('The AWS CLI config is invalid') from None
    return config


def _classic_s3_config(argv: list[str], env: dict[str, str]) -> RawConfigParser:
    """Copy the CLI config and select the classic client for the active profile."""
    config = _read_aws_config(env.get('AWS_CONFIG_FILE', '~/.aws/config'), env)
    selected = argv[argv.index('--profile') + 1] if '--profile' in argv else env.get(
        'AWS_PROFILE', env.get('AWS_DEFAULT_PROFILE'))
    profile = selected or 'default'
    sections: list[str] = []
    for section in cast(list[str], config.sections()):
        try:
            if (section == 'default' and profile == 'default') or shlex.split(section) == ['profile', profile]:
                sections.append(section)
        except ValueError:
            continue
    if not sections:
        if selected is not None:
            credentials = _read_aws_config(env.get('AWS_SHARED_CREDENTIALS_FILE', '~/.aws/credentials'), env)
            if not credentials.has_section(profile):
                return config
        section = 'default' if profile == 'default' else f'profile {shlex.quote(profile)}'
        config.add_section(section)
        sections.append(section)
    for section in sections:
        options = config[section].get('s3', '').splitlines()
        settings = [line for line in options if line.partition('=')[0].strip() != 'preferred_transfer_client']
        config.set(section, 's3', '\n' + '\n'.join([*settings, 'preferred_transfer_client = classic']))
    return config


def _run_counted_cost_explorer(argv: list[str], attempts: paid_calls.CostExplorerAttempts, *,
                               capture_output: bool, text: bool, timeout: float, check: bool,
                               env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    pipe = subprocess.PIPE if capture_output else None
    try:
        child: subprocess.Popen[str] = subprocess.Popen(argv, stdout=pipe, stderr=pipe, text=text, env=env)
    except BaseException:
        attempts.count -= 1
        raise
    with child:
        try:
            stdout, stderr = child.communicate(timeout=timeout)
        except BaseException:
            child.kill()
            raise
        result = subprocess.CompletedProcess(argv, child.wait(), stdout, stderr)
    if check:
        result.check_returncode()
    return result


def execute_command(arguments: Sequence[str], *, capture_output: bool, text: bool,
                    timeout: float, check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    command = aws_service_operation(arguments)
    argv = command_arguments(arguments)
    if command == COST_EXPLORER_READ:
        env = dict(os.environ if env is None else env, AWS_MAX_ATTEMPTS='1')
        if '--no-paginate' not in argv:
            argv.append('--no-paginate')
        if (attempts := paid_calls.cost_explorer_attempts.get()) is not None and attempts.count:
            return _run_counted_cost_explorer(argv, attempts, capture_output=capture_output, text=text,
                                              timeout=timeout, check=check, env=env)
    if command is None or (command[0] != 's3api' and command != ('s3', 'cp')):
        return subprocess.run(argv, capture_output=capture_output, text=text, timeout=timeout, check=check, env=env)
    # Keep the CLI's retry and pagination rules. Count each attempt using its UTC send time.
    argv.append('--debug')
    environment = dict(os.environ if env is None else env, TZ='UTC')
    if command == ('s3', 'cp'):
        config = _classic_s3_config(argv, environment)
        # CRT transfers do not emit Botocore send events.
        with NamedTemporaryFile(mode='w') as config_file:
            config.write(config_file)
            config_file.flush()
            environment['AWS_CONFIG_FILE'] = config_file.name
            result = _run_counted_s3(argv, capture_output=capture_output, timeout=timeout, env=environment)
    else:
        result = _run_counted_s3(argv, capture_output=capture_output, timeout=timeout, env=environment)
    if check:
        result.check_returncode()
    return result


class AwsUnavailable(RuntimeError):
    pass


# AWS gives these codes when it refuses the key itself, not one action.
KEY_REFUSED_CODES = frozenset(('AuthFailure', 'InvalidClientTokenId', 'UnrecognizedClientException',
                               'SignatureDoesNotMatch', 'ExpiredToken', 'ExpiredTokenException',
                               'InvalidAccessKeyId'))


def aws_error_code(error: AwsUnavailable, *, first_attempt_of: str = '', allow_status: bool = False,
                   operation: str = '') -> str:
    """Read the AWS error code from the CLI header.

    A first attempt requires a named service code, a matching operation, and zero retries.
    """
    code_pattern = r'[A-Z][a-z][A-Za-z0-9]*(?:\.[A-Z][a-z][A-Za-z0-9]*)*'
    if allow_status and not first_attempt_of:
        code_pattern += r'|[1-5][0-9]{2}'
    match = re.match(
        r'\s*(?:aws: \[ERROR\]: )?An error occurred '
        + rf'\((?P<code>{code_pattern})\)'
        + r' when calling the (?P<operation>[A-Z][A-Za-z0-9]*) operation'
        + r'(?: \(reached max retries: (?P<retries>[0-9]+)\))?(?::|\Z)', str(error))
    if not match or (operation and match['operation'] != operation):
        return ''
    if first_attempt_of and (match['operation'] != first_attempt_of or match['retries'] not in (None, '0')):
        return ''
    return match['code']


@dataclass(frozen=True)
class InstanceEvidence:
    instance_id: str
    generation: str
    state: ledger.InstanceState
    observed_at: int


@final
class AwsCli:
    def __init__(self, profile: str, region: str, timeout_s: float,
                 execute: AwsExecutor = execute_command) -> None:
        self.profile = profile
        self.region = region
        self.timeout_s = timeout_s
        self.execute = execute

    def in_region(self, region: str) -> AwsCli:
        """Keep the executor and credentials when selecting a region."""
        return self if region == self.region else AwsCli(self.profile, region, self.timeout_s, self.execute)

    def _run(self, service: str, operation: str, arguments: Sequence[str], timeout_s: float) -> str:
        attempts = paid_calls.cost_explorer_attempts.get() if (service, operation) == COST_EXPLORER_READ else None
        if attempts is not None:
            attempts.start()
            started_attempt = attempts.count
            try:
                return self._run_once(service, operation, arguments, timeout_s)
            except AwsUnavailable as error:
                code = aws_error_code(error, allow_status=True, operation='GetCostAndUsage')
                if not (code in ('LimitExceededException', 'RequestLimitExceeded', 'InternalError',
                                 'InternalFailure', 'ServiceUnavailable', '429')
                        or code.startswith(('Throttl', 'TooManyRequests', 'RequestTimeout'))
                        or len(code) == 3 and code.startswith('5') and code.isdecimal()):
                    raise
            except subprocess.TimeoutExpired:
                if attempts.count < started_attempt:
                    raise
            attempts.start()
        return self._run_once(service, operation, arguments, timeout_s)

    def _run_once(self, service: str, operation: str, arguments: Sequence[str], timeout_s: float) -> str:
        result = self.execute(['aws', '--profile', self.profile, '--region', self.region,
                               service, operation, *arguments, '--output', 'json'], capture_output=True, text=True,
                              timeout=timeout_s, check=False)
        if result.returncode:
            diagnostic = result.stderr.strip()
            if service in ('s3', 's3api') and (header := re.search(r'^aws: \[ERROR\]: ', diagnostic, re.MULTILINE)):
                if header.start():
                    diagnostic = '\n'.join((diagnostic[header.start():], diagnostic[:header.start()].rstrip()))
            raise AwsUnavailable(diagnostic or f'{operation}: failed')
        if service in ('s3', 's3api') and result.stderr:
            print(result.stderr, file=sys.stderr, end='')
        return result.stdout

    def call(self, operation: str, *arguments: str, service: str = 'ec2',
             timeout_s: float | None = None) -> dict[str, object]:
        stdout = self._run(service, operation, arguments, self.timeout_s if timeout_s is None else timeout_s)
        if not stdout.strip() or service == 'cloudformation' and operation == 'deploy':
            return {}
        raw = cast(object, json.loads(stdout))
        if not isinstance(raw, dict):
            raise AwsUnavailable(f'{operation}: invalid reply')
        return cast(dict[str, object], raw)

    def ec2_dry_run(self, operation: str, *arguments: str, timeout_s: float | None = None) -> None:
        """Require AWS to confirm permission with DryRunOperation."""
        try:
            _ = self._run('ec2', operation, (*arguments, '--dry-run'), self.timeout_s if timeout_s is None else timeout_s)
        except AwsUnavailable as error:
            if aws_error_code(error) == 'DryRunOperation':
                return
            raise
        raise AwsUnavailable(f'{operation}: expected a dry-run response')

    def observe(self, instance_id: str, now: int, *, timeout_s: float | None = None) -> InstanceEvidence:
        row = self.call('describe-instances', '--instance-ids', instance_id, timeout_s=timeout_s)
        try:
            reservations = cast(list[dict[str, object]], row['Reservations'])
            instances = [instance for reservation in reservations
                         for instance in cast(list[dict[str, object]], reservation['Instances'])]
            if len(instances) != 1 or instances[0].get('InstanceId') != instance_id:
                raise AwsUnavailable('instance identity does not match')
            instance = instances[0]
            state = cast(dict[str, object], instance['State']).get('Name')
            generation = instance.get('LaunchTime')
            if state not in get_args(ledger.InstanceState) or state == 'unknown' or not isinstance(generation, str) or not generation:
                raise AwsUnavailable('instance lifecycle evidence is incomplete')
            return InstanceEvidence(instance_id, f'{instance_id}:{generation}', cast(ledger.InstanceState, state), now)
        except (KeyError, TypeError, AttributeError, IndexError) as error:
            raise AwsUnavailable('instance lifecycle reply is malformed') from error
