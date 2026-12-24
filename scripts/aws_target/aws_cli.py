"""Run AWS CLI calls with one bound and one failure type."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import json
import os
import re
import subprocess
from typing import Protocol, cast, final

from scripts.aws_target import paid_calls


COST_EXPLORER_READ = ('ce', 'get-cost-and-usage')


@dataclass(frozen=True)
class GateAwsCliCall:
    service: str
    operation: str
    started_at: float
    ended_at: float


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
    if command == ('ec2', 'run-instances'):
        env = dict(os.environ if env is None else env, AWS_MAX_ATTEMPTS='1')
    if command == COST_EXPLORER_READ:
        env = dict(os.environ if env is None else env, AWS_MAX_ATTEMPTS='1')
        if '--no-paginate' not in argv:
            argv.append('--no-paginate')
        if (attempts := paid_calls.cost_explorer_attempts.get()) is not None and attempts.count:
            return _run_counted_cost_explorer(argv, attempts, capture_output=capture_output, text=text,
                                              timeout=timeout, check=check, env=env)
    return subprocess.run(argv, capture_output=capture_output, text=text, timeout=timeout, check=check, env=env)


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
        if attempts is None:
            return self._run_once(service, operation, arguments, timeout_s)
        for _ in range(attempts.retries):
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
