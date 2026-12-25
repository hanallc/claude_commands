"""Validate fixture commands with the installed AWS CLI and a closed local port.

The scanner reads production Python files in this directory and its subdirectories.
It finds literal argument lists, simple aliases, and some local helpers.
It can miss arguments built at runtime, indirect calls, and shell commands.
During collection, the process guard checks AWS commands that reach subprocess.
"""
from __future__ import annotations

import ast
from collections import deque
from collections.abc import Callable, Generator, Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
import errno
import io
import json
from functools import lru_cache
from importlib import import_module
from io import StringIO
from multiprocessing import get_context
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from types import CodeType
from typing import ParamSpec, TypeVar, cast, override
import unittest
from unittest import mock

from scripts.aws_target import admin_secrets, deploy, plan_identity, plan_run, test_deploy, test_plan_identity, test_test_identity
from scripts.aws_target.aws_cli import AwsCli, AwsExecutor, command_arguments, execute_command
from scripts.aws_target.aws_cli_host_test_support import AwsCliHosts
from scripts.lib import process_supervisor

SOURCE = Path(__file__).resolve().parent
MODEL = Path('iam/2010-05-08/service-2.sdk-extras.json')
T = TypeVar('T')
P = ParamSpec('P')

# Reuse fake calls. The source check identifies uncovered call sites.
SCENARIOS = {
    'test_aws_target.CpuGateImageAlertTests': (
        'test_missing_image_alert_waits_for_configured_check_and_repeat_intervals',),
    'test_aws_target.SpotPlacementTests': (
        'test_refusals_pause_growth_until_the_next_hour_and_keep_partial_scores',),
    'test_measurement.MeasurementTests': (
        'test_controller_schedules_one_account_charge_query_and_local_reports_never_repeat_it',),
    'test_deploy.CloudTrailExportTests': (
        'test_cloudtrail_export_publishes_sorted_counts_after_all_pages',
        'test_cloudtrail_dry_run_checks_file_and_terminal_without_unlocking',
    ),
    'test_deploy.DeploymentTests': (
        'test_regional_gate_stack_reuses_home_resources_and_copies_missing_image',
        'test_gate_up_prices_replacement_images_before_copy_and_removes_old_images_after_publication',
        'test_cpu_gate_image_recovers_or_removes_an_interrupted_upload_and_registration',
        'test_regional_stack_whose_first_create_failed_is_removed_before_the_new_deploy',
        'test_gate_setup_proves_each_saved_gpu_type_and_the_result_transfer',
        'test_gate_trial_commands_change_only_the_home_stack_type_parameter',
        'test_quota_request_uses_admin_credentials_and_continues_after_regional_failures',
        'test_down_removes_regional_stack_and_copied_image_before_snapshot',
        'test_down_removes_only_the_deployments_lazy_gpu_buckets',
        'test_down_removes_resources_and_preserves_spend_and_other_profiles',
        'test_retire_gate_regions_deletes_verified_stacks_and_reports_storage',
        'test_create_saved_image_tags_the_image_and_snapshot',
        'test_a_limit_change_during_the_foundation_deploy_refuses_the_next_change',
        'test_create_reservation_failures_report_events_reason_status_and_redact',
        'test_foundation_preparation_refusal_discards_the_reservation',
        'test_empty_update_is_success_without_execution_or_compute_request',
        'test_lost_update_creation_response_discards_the_recovered_change_set',
        'test_quota_status_reads_with_plan_key_and_prints_newest_request_without_ids',
        'test_prices_lists_all_region_type_zone_combinations_without_ids',
        'test_scaler_key_cleans_stale_and_unconfirmed_keys',
        'test_remove_gate_image_switches_to_the_official_image_before_deleting_the_gate_image',
        'test_remove_gate_image_reads_events_when_the_update_wait_fails',
        'test_remove_hana_snapshots_checks_both_before_deletion',
    ),
    'test_cloud_gate.CloudGateTests': (
        'test_expired_pending_sweep_searches_both_regions',
        'test_expired_uncertain_launch_keeps_reservation_until_reconciliation',
        'test_stopped_instance_reports_a_confirmed_spot_interruption',
        'test_reconcile_closes_the_missing_box_in_a_batch',
        'test_worker_confirms_termination_after_the_request_times_out',
        'test_current_files_upload_once_and_use_a_signed_home_get_in_the_fallback_region',
    ),
    'test_instance_catalog.InstanceCatalogTests': (
        'test_keeps_the_last_catalog_when_a_daily_refresh_fails',),
    'test_gate_wait.WaitProgramTests': (
        'test_the_wait_program_reads_the_credentials_and_the_box_state',),
    'test_gate_instances.GateInstancesTests': (
        'test_reads_next_page_with_the_service_token',),
    'test_teardown.GateBucketRemovalTests': (
        'test_down_empties_the_home_gate_bucket_and_retries_after_a_late_write',),
    'test_gpu_size_trial.GpuOnlineTests': (
        'test_upload_uses_s3_cp_at_the_multipart_limit',
        'test_input_bucket_created_during_setup_is_checked_and_reused',
        'test_archive_plan_write_failure_aborts_the_multipart_upload',
        'test_archive_run_books_the_get_and_reports_the_archive_cost',
        'test_archive_reports_the_result_after_the_worker_offers_multipart_links',
        'test_hana_books_the_uploaded_bundle_only_outside_the_home_region',
        'test_resumed_comparison_reads_the_missing_archive_size_from_s3',
        'test_hana_nextest_uses_the_cheapest_offer_within_quota_and_settles',
        'test_results_and_resolution_precede_next_launch',
        'test_hana_quota_counts_pending_and_running_instances_with_scaler_reads',
    ),
    'test_plan_identity.PlanIdentityTests': (
        'test_create_encrypts_one_key_and_repeat_keeps_the_matching_key',
        'test_encryption_failure_revokes_the_key_and_keeps_output_private',
        'test_late_key_is_revoked_on_the_next_approved_run',
        'test_changed_config_updates_the_policy_without_replacing_the_key',
        'test_down_deletes_the_key_before_the_user_and_policy',
    ),
    'test_test_identity.TestIdentityTests': (
        'test_install_check_and_replace_key_for_same_account',),
    'test_plan_run.GatePlanTests': (
        'test_existing_stacks_pass_in_configured_order',
        'test_plan_reuses_saved_regional_image_by_id',
    ),
}

type Operation = tuple[str, str]


def operation_index(arguments: Sequence[str]) -> int:
    index = 1
    while arguments[index] in ('--profile', '--region'):
        index += 2
    return index


@dataclass(frozen=True, order=True)
class CallSite:
    path: str
    line: int
    column: int

    @override
    def __str__(self) -> str:
        return f'{self.path}:{self.line}:{self.column + 1}'


@lru_cache
def source_path(filename: str) -> Path:
    return Path(filename).absolute().relative_to(SOURCE, walk_up=True)


@lru_cache
def source_positions(code: CodeType) -> tuple[tuple[int | None, int | None, int | None, int | None], ...]:
    return tuple(code.co_positions())


def source_frames() -> Iterator[CallSite]:
    frame = sys._getframe(1)  # pyright: ignore[reportPrivateUsage]
    while frame:
        relative = source_path(frame.f_code.co_filename)
        if relative.parts[0] != '..' and production_file(relative):
            line, _, column, _ = source_positions(frame.f_code)[frame.f_lasti // 2]
            if line is not None and column is not None:
                yield CallSite(str(relative), line, column)
        frame = frame.f_back


def production_file(path: Path) -> bool:
    return not path.name.startswith('test_') and not path.stem.endswith('_test_support')


@dataclass(frozen=True)
class ReplayFile:
    index: int
    root_offset: int
    relative_path: Path
    contents: bytes
    present: bool


@dataclass(frozen=True)
class CliCommand:
    arguments: tuple[str, ...]
    operation: Operation
    model: bytes
    files: tuple[ReplayFile, ...]


class CommandCollection:
    def __init__(self, root: Path) -> None:
        self.root: Path = root.resolve()
        self.commands: dict[CliCommand, set[CallSite]] = {}
        self.fixture: str = ''
        self.refusals: list[str] = []

    def refusal(self, reason: str) -> AssertionError:
        message = f'{self.fixture}: {reason}'
        self.refusals.append(message)
        return AssertionError(message)

    def fixture_path(self, name: str) -> Path:
        if not name.startswith(str(self.root) + '/') or not Path(os.path.normpath(name)).is_relative_to(self.root):
            raise self.refusal('AWS CLI argument refers to a file outside the fixture directory')
        path = Path(name).resolve()
        if not path.is_relative_to(self.root):
            raise self.refusal('AWS CLI argument refers to a file outside the fixture directory')
        if path != Path(os.path.normpath(name)):
            raise self.refusal('Cannot replay an AWS CLI file reference through a symbolic link')
        return path

    def file_arguments(self, arguments: Sequence[str], start: int) -> Iterator[tuple[int, int, bool]]:
        operation = tuple(arguments[start:start + 2])
        positional_files: set[int] = set()
        if operation == ('s3', 'cp'):
            operands = arguments[start + 2:start + 4]
            if len(operands) != 2 or any(word.startswith('-') for word in operands):
                raise self.refusal('Cannot classify the AWS s3 cp file arguments')
            positional_files.update(index for index, word in enumerate(operands, start + 2)
                                    if not word.startswith('s3://'))
        if operation == ('s3api', 'get-object'):
            options = {'--bucket', '--key', '--range', '--output'}
            index = start + 2
            while index < len(arguments):
                word = arguments[index]
                option, joined, _ = word.partition('=')
                if option in options:
                    index += 1 if joined else 2
                    continue
                if word.startswith('-'):
                    raise self.refusal('Cannot classify the AWS s3api get-object output file')
                positional_files.add(index)
                index += 1
            if len(positional_files) != 1:
                raise self.refusal('Cannot classify the AWS s3api get-object output file')

        for index, word in enumerate(arguments):
            previous = arguments[index - 1] if index else ''
            option, joined, value = word.partition('=')
            offset = len(option) + 1 if joined and option.startswith('--') else 0
            argument = value if offset else word
            file_option = option if offset else previous if not word.startswith('--') else ''
            if argument.startswith(('file://', 'fileb://')):
                yield index, offset + argument.index('://') + 3, True
            elif 'file://' in word or 'fileb://' in word:
                raise self.refusal('Cannot classify an AWS CLI file reference')
            elif len(file_option) > 2 and file_option.startswith('--') and any(
                    flag.startswith(file_option) for flag in ('--template-file', '--body', '--ca-bundle')):
                yield index, offset, not '--body'.startswith(file_option)
            elif index in positional_files:
                yield index, 0, False

    def collect(self, arguments: Sequence[str], environment: dict[str, str] | None = None) -> None:
        if Path(arguments[0]).name != 'aws':
            return
        start = operation_index(arguments)
        operation = arguments[start], arguments[start + 1]
        extras = (environment or {}).get('AWS_DATA_PATH')
        model = self.fixture_path(str(Path(extras) / MODEL)).read_bytes() if extras else b''
        words = list(arguments)
        files: list[ReplayFile] = []
        for index, offset, read_contents in self.file_arguments(arguments, start):
            word = arguments[index]
            name = self.fixture_path(word[offset:])
            relative = name.relative_to(self.root)
            present = name.is_file()
            contents = name.read_bytes() if read_contents and present else b''
            files.append(ReplayFile(index, offset, relative, contents, present))
            # Keep the exact suffix, including any trailing slash.
            words[index] = word[:offset] + word[offset + len(str(self.root)):]
        command = CliCommand(tuple(words), operation, model, tuple(files))
        self.commands.setdefault(command, set()).update(source_frames())

    def fake_binary(self, arguments: Sequence[str], environment: dict[str, str] | None) -> Path:
        path = shutil.which(arguments[0], path=(os.environ if environment is None else environment).get('PATH', ''))
        if path is None or not Path(path).resolve().is_relative_to(self.root):
            raise self.refusal('AWS command has no fixture executor')
        return Path(path).absolute()

    def execute_fixture_binary(self, arguments: Sequence[str], *, capture_output: bool, text: bool,
                               timeout: float, check: bool, env: dict[str, str] | None = None
                               ) -> subprocess.CompletedProcess[str]:
        path = self.fake_binary(arguments, env)
        return test_deploy.FixtureExecutor(path.parent.parent).run(
            [*arguments, '--cli-error-format', 'legacy'], capture_output=capture_output,
            text=text, timeout=timeout, check=check, env=env)

    def aws_executor(self, execute: AwsExecutor) -> AwsExecutor:
        def capture(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
                    check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            self.collect(arguments, env)
            fake = self.execute_fixture_binary if execute is execute_command else execute
            return fake(arguments, capture_output=capture_output, text=text, timeout=timeout, check=check, env=env)
        return capture

    def fixture_executor(self, execute: Callable[P, T]) -> Callable[P, T]:
        def capture(*args: P.args, **kwargs: P.kwargs) -> T:
            self.collect(cast(Sequence[str], args[1]), cast(dict[str, str] | None, kwargs.get('env')))
            return execute(*args, **kwargs)
        return capture


type ProcessWord = str | bytes | os.PathLike[str] | os.PathLike[bytes]


def shell_names_aws(command: str) -> bool:
    try:
        words = shlex.shlex(command, posix=True, punctuation_chars=True)
        words.whitespace_split = True
        if any(Path(word).name == 'aws' for word in words):
            return True
    except ValueError:
        # Check command text with incomplete shell quoting too.
        pass
    return re.search(r"""(?:^|[\s/|&;(<"'\`])aws(?=$|[\s|&;()<>"'\`])""", command) is not None


def run_fixtures(names: Sequence[str], collection: CommandCollection, endpoint: str, path: str) -> None:
    original_init = AwsCli.__init__
    original_plan_init = plan_run.PlanRun.__init__
    original_admin_executor = admin_secrets.AdminSecretSession.executor
    captured_executors: list[AwsExecutor] = []
    original_init_process = subprocess.Popen.__init__
    environment = fake_environment(collection.root, endpoint, path)

    def admin_executor(session: admin_secrets.AdminSecretSession, execute: admin_secrets.AdminExecutor, *,
                       single_attempt: bool = False) -> admin_secrets.AdminExecutor:
        wrapped = original_admin_executor(session, collection.aws_executor(execute), single_attempt=single_attempt)
        captured_executors.append(wrapped)
        return wrapped

    def init(api: AwsCli, profile: str, region: str, timeout_s: float,
             execute: AwsExecutor = execute_command) -> None:
        # The plan and admin wrappers capture after they remove the profile.
        if execute is execute_command or (profile != 'plan' and not any(
                execute is wrapped for wrapped in captured_executors)):
            execute = collection.aws_executor(execute)
            captured_executors.append(execute)
        original_init(api, profile, region, timeout_s, execute)

    def plan_init(plan: plan_run.PlanRun, load_credential: Callable[[], plan_identity.PlanCredentials],
                  executor: AwsExecutor, pause: Callable[[float], None]) -> None:
        original_plan_init(plan, load_credential, collection.aws_executor(executor), pause)

    def printed_command(arguments: Sequence[str]) -> list[str]:
        words = command_arguments(arguments)
        collection.collect(words)
        return words

    def guarded_init(process: subprocess.Popen[str] | subprocess.Popen[bytes],
                     args: ProcessWord | Sequence[ProcessWord], *positional: object, **kwargs: object) -> None:
        words = [os.fsdecode(args)] if isinstance(args, (str, bytes, os.PathLike)) else list(map(os.fsdecode, args))
        extra = list(positional)
        executable = cast(ProcessWord | None, extra[1] if len(extra) > 1 else kwargs.get('executable'))
        program = Path(os.fsdecode(executable) if executable is not None else (words[0] if words else '')).name
        shell = extra[7] if len(extra) > 7 else kwargs.get('shell', False)
        commands = words[:1] if shell or isinstance(args, (str, bytes)) else []
        if program in ('sh', 'bash', 'zsh', 'dash', 'ksh'):
            commands.extend(words[index + 1] for index in range(1, len(words) - 1)
                            if re.fullmatch(r'-[a-zA-Z]*c[a-zA-Z]*|--command', words[index]))
        if any(shell_names_aws(command) for command in commands) and (shell or program != 'aws'):
            raise collection.refusal('AWS shell command has no fixture executor')
        if program == 'aws':
            if shell or not words or Path(words[0]).name != 'aws':
                raise collection.refusal('AWS command has no fixture executor')
            fixture_env = cast(dict[str, str] | None, extra[9] if len(extra) > 9 else kwargs.get('env'))
            fake = collection.fake_binary([os.fsdecode(executable)] if executable is not None else words, fixture_env)
            collection.collect(words, fixture_env)
            actual = dict(os.environ) if fixture_env is None else fixture_env
            safe_env = ({key: value for key, value in actual.items() if not key.startswith('AWS_')}
                        | {key: value for key, value in environment.items() if key.startswith('AWS_')})
            for index, key, value in ((1, 'executable', fake), (9, 'env', safe_env)):
                if len(extra) > index:
                    extra[index] = value
                else:
                    kwargs[key] = value
        cast(Callable[..., None], original_init_process)(process, args, *extra, **kwargs)

    output = StringIO()
    # The first test load in a process starts its test run folder and sets TMPDIR (python_startup/sitecustomize.py).
    # Load before the fixture environment, so that start cannot move tempfile out of the fixture root.
    suites = [(name, unittest.TestLoader().loadTestsFromName(name)) for name in names]
    with (mock.patch.dict(os.environ, environment, clear=True),
            mock.patch.object(tempfile, 'tempdir', str(collection.root)),
            mock.patch.object(subprocess.Popen, '__init__', new=guarded_init),
            mock.patch.object(AwsCli, '__init__', new=init),
            mock.patch.object(plan_run.PlanRun, '__init__', new=plan_init),
            mock.patch.object(admin_secrets.AdminSecretSession, 'executor', new=admin_executor),
            mock.patch.object(deploy, 'command_arguments', new=printed_command),
            mock.patch.object(test_plan_identity.Commands, 'execute',
                              new=collection.fixture_executor(test_plan_identity.Commands.execute)),
            mock.patch.object(test_test_identity.IdentityCommands, 'execute',
                              new=collection.fixture_executor(test_test_identity.IdentityCommands.execute)),
            redirect_stdout(output), redirect_stderr(output)):
        for name, tests in suites:
            collection.fixture = name
            result = unittest.TextTestRunner(stream=output, verbosity=0).run(tests)
            if collection.refusals:
                raise AssertionError('\n'.join(collection.refusals))
            if not result.wasSuccessful() or result.skipped:
                skipped = ', '.join(test.id() for test, _ in result.skipped)
                raise AssertionError(f'{name}: fixture failed or skipped {skipped}\n' + output.getvalue()[-5500:])
            _ = output.seek(0)
            _ = output.truncate()


def literal(node: ast.expr) -> str:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ''


def call_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        if node.attr == 'call' and ast.unparse(node.value) in ('subprocess', 'self.tailnet', 'probe'):
            return ''
        return node.attr
    if isinstance(node, ast.Call) and node.args and call_name(node.func) == 'partial':
        return call_name(node.args[0])
    return ''


type Scopes = tuple[tuple[str, set[str]], ...]
type Selectors = tuple[tuple[str, Scopes], ...]


def aws_calls(tree: ast.AST) -> Iterator[ast.Call]:
    builders = {'call', 'ec2_dry_run'}
    calls: list[tuple[ast.Call, str]] = []
    aliases: list[tuple[str, str]] = []
    assignments: list[tuple[str, ast.expr]] = []
    # A selector can refer to a parameter of any enclosing function.
    pending: deque[tuple[ast.AST, Scopes, Selectors]] = deque([(tree, (), ())])
    while pending:
        node, scopes, selectors = pending.popleft()
        if isinstance(node, ast.FunctionDef):
            scopes += ((node.name, {arg.arg for arg in node.args.args}),)
        elif isinstance(node, ast.Name) and selectors:
            for callee, owners in selectors:
                aliases.extend((name, callee) for name, parameters in owners if node.id in parameters)
        elif isinstance(node, ast.ImportFrom):
            aliases.extend((alias.asname, alias.name) for alias in node.names if alias.asname)
        elif isinstance(node, ast.Assign):
            assignments.extend((target.id, node.value) for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            assignments.append((node.target.id, node.value))
        elif isinstance(node, ast.Call):
            callee = call_name(node.func)
            calls.append((node, callee))
            if scopes and callee and node.args:
                count = 2 if literal(node.args[0]) == 'iam' else 1
                pending.append((node.func, scopes, selectors))
                for index, arg in enumerate(node.args):
                    active = selectors + ((callee, scopes),) if index < count else selectors
                    pending.append((arg, scopes, active))
                pending.extend((keyword, scopes, selectors) for keyword in node.keywords)
                continue
        pending.extend((child, scopes, selectors) for child in ast.iter_child_nodes(node))

    aliases.extend((target, call_name(value)) for target, value in assignments)
    commands: set[str] = set()
    def aws_arguments(node: ast.expr) -> bool:
        if isinstance(node, (ast.List, ast.Tuple)):
            return bool(node.elts and literal(node.elts[0]) == 'aws')
        return isinstance(node, ast.Name) and node.id in commands

    while True:
        discovered = {target for target, name in aliases if name in builders}
        argv_aliases = {target for target, value in assignments if aws_arguments(value)}
        if discovered <= builders and argv_aliases <= commands:
            break
        builders.update(discovered)
        commands.update(argv_aliases)

    for call, name in calls:
        if name in builders or any(aws_arguments(arg) for arg in call.args):
            yield call


def source_calls(root: Path = SOURCE) -> set[CallSite]:
    sites: set[CallSite] = set()
    for path in root.rglob('*.py'):
        if not production_file(path):
            continue
        source = path.read_text()
        tree = ast.parse(source, filename=str(path))
        # Every call needs parentheses. Escapes and adjacent literals can spell aws in pieces.
        if '(' not in source:
            continue
        if (source.isascii() and 'call' not in source and 'ec2_dry_run' not in source
                and '\\' not in source and not all(letter in source for letter in 'aws')):
            continue
        sites.update(CallSite(str(path.relative_to(root)), node.lineno, node.col_offset) for node in aws_calls(tree))
    return sites


def fake_environment(root: Path, endpoint: str, path: str) -> dict[str, str]:
    config = root / 'aws-config'
    credentials = root / 'aws-credentials'
    config.touch()
    credentials.touch()
    return {
        'PATH': path, 'HOME': str(root), 'TMPDIR': str(root), 'AWS_CONFIG_FILE': str(config),
        'AWS_SHARED_CREDENTIALS_FILE': str(credentials), 'AWS_MAX_ATTEMPTS': '1', 'AWS_ENDPOINT_URL': endpoint,
        'AWS_EC2_METADATA_DISABLED': 'true', 'AWS_PAGER': '',
        'AWS_ACCESS_KEY_ID': 'AKIAFAKEFAKEFAKE', 'AWS_SECRET_ACCESS_KEY': 'fixture-secret',
    }


def run_command(arguments: list[str], environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(arguments, capture_output=True, text=True, env=environment, timeout=CLI_TIME_LIMIT_S, check=False)


@dataclass(frozen=True)
class CliCall:
    """One prepared CLI call: the program and its words, and the environment."""
    arguments: list[str]
    environment: dict[str, str]


def prepare_call(binary: str, root: Path, endpoint: str, item: tuple[int, CliCommand]) -> CliCall:
    """Write the call folder and its files, and give the words and the environment of the call."""
    index, command = item
    words = command.arguments
    profile = words[words.index('--profile') + 1] if '--profile' in words else ''
    work = root / f'call-{index}'
    work.mkdir()
    environment = fake_environment(work, endpoint, str(Path(binary).parent) + os.pathsep + os.defpath)
    environment.update(HTTPS_PROXY=endpoint, HTTP_PROXY=endpoint, ALL_PROXY=endpoint, NO_PROXY='')
    arguments = list(words)
    for file in command.files:
        if file.present:
            local = work / file.relative_path
            local.parent.mkdir(parents=True, exist_ok=True)
            _ = local.write_bytes(file.contents)
        word = words[file.index]
        arguments[file.index] = word[:file.root_offset] + str(work) + word[file.root_offset:]
    if profile:
        credentials = work / 'credentials'
        _ = credentials.write_text(f'[{profile}]\naws_access_key_id = AKIAFAKEFAKEFAKE\naws_secret_access_key = fixture-secret\n')
        environment['AWS_SHARED_CREDENTIALS_FILE'] = str(credentials)
        del environment['AWS_ACCESS_KEY_ID'], environment['AWS_SECRET_ACCESS_KEY']
    if command.model:
        model = work / MODEL
        model.parent.mkdir(parents=True)
        _ = model.write_bytes(command.model)
        environment['AWS_DATA_PATH'] = str(work)
    arguments = [binary, '--endpoint-url', endpoint, *arguments[1:]]
    if '--cli-error-format' in words:
        return CliCall(arguments, environment)
    # A call without its own error format gets the words that the production executor gives.
    return CliCall(command_arguments(['aws', *arguments[1:]]), environment)


def validate(binary: str, root: Path, endpoint: str, item: tuple[int, CliCommand]) -> str:
    call = prepare_call(binary, root, endpoint, item)
    try:
        result = run_command(call.arguments, call.environment)
    except subprocess.TimeoutExpired:
        return cli_verdict(item[1], endpoint, CLI_TIMED_OUT)
    return cli_verdict(item[1], endpoint, CliReply(result.returncode, result.stderr))


@dataclass(frozen=True)
class CliReply:
    """The exit status and the error text of one CLI call."""
    returncode: int
    stderr: str


@dataclass(frozen=True)
class CliTimedOut:
    """The CLI call passed its time limit."""


CLI_TIMED_OUT = CliTimedOut()
CLI_TIME_LIMIT_S = 15


def cli_verdict(command: CliCommand, endpoint: str, reply: CliReply | CliTimedOut) -> str:
    """Give an empty verdict when the CLI parsed the call and stopped only at the closed endpoint."""
    service, operation = command.operation
    if isinstance(reply, CliTimedOut):
        return f'{service} {operation}: the CLI timed out'
    if (service, operation) == ('configure', 'export-credentials') and reply.returncode == 0:
        return ''
    error = reply.stderr.strip().splitlines()
    if reply.returncode != 252 and error:
        endpoint_error = rf'Could not connect to the endpoint URL: "{re.escape(endpoint)}(?:[/?][^"]*)?"'
        proxy_error = rf'Failed to connect to proxy URL: "{re.escape(endpoint)}"'
        transfer = r'(?:(?:upload|download|copy) failed: .+ to .+ )?' if command.operation == ('s3', 'cp') else ''
        last_line = error[-1].removeprefix('aws: [ERROR]: ')
        if re.fullmatch(rf'{transfer}(?:{endpoint_error}|{proxy_error})', last_line):
            return ''
    return f'{service} {operation}: exit {reply.returncode}: {error[-1][:460] if error else "no error text"}'


# The driver runs in the interpreter of the installed CLI. It runs the site setup of the CLI program once,
# then each call as a new CLI process would: its own environment, data path, arguments and empty input.
CLI_DRIVER = r'''import io, json, os, sys
from contextlib import redirect_stderr, redirect_stdout
program, requests, replies = sys.argv[1], os.fdopen(int(sys.argv[2])), os.fdopen(int(sys.argv[3]), 'w')
linux = sys.platform == 'linux'
if linux:
    import gc, runpy, tempfile, time
    host = runpy.run_path(sys.argv[4])
    home, paths_from_home = host['_load'](program)
    # A large error message must not block the child while the parent waits for its exit.
    result = tempfile.TemporaryFile(mode='w+', encoding='utf-8', dir=home)
    from botocore.exceptions import UnknownServiceError
else:
    source = open(program).read()
    exec(compile(source[:source.index('import awscli.clidriver')], program, 'exec'), {'__name__': 'aws_cli_setup'})
import awscli, awscli.clidriver
data = os.path.join(os.path.dirname(os.path.abspath(awscli.__file__)), 'data')
# Only the parent builds the command tables. Each child gets an unused session.
previous = None
driver = None
for line in requests:
    request = json.loads(line)
    if request is None:
        times = os.times()
        print(json.dumps([time.process_time(), times.children_user + times.children_system]), file=replies, flush=True)
        break
    os.environ.clear()
    os.environ.update(request['environment'])
    if os.environ.get('LC_CTYPE', '') == 'UTF-8':
        os.environ['LC_CTYPE'] = 'en_US.UTF-8'
    paths = [os.path.expanduser(os.path.expandvars(path)) for path in os.environ['AWS_DATA_PATH'].split(os.pathsep)] if 'AWS_DATA_PATH' in os.environ else []
    os.environ['AWS_DATA_PATH'] = os.pathsep.join([*paths, data])
    sys.argv = [sys.argv[0], *request['words']]
    if linux:
        words = request['words']
        if '--debug' in words:
            driver = previous = None
        else:
            with open(os.environ['AWS_CONFIG_FILE'], 'rb') as config, open(os.environ['AWS_SHARED_CREDENTIALS_FILE'], 'rb') as credentials:
                key = config.read(), credentials.read()
            # prepare_call writes only the IAM extension in a custom data path.
            if paths:
                with open(os.path.join(paths[0], 'iam/2010-05-08/service-2.sdk-extras.json'), 'rb') as model:
                    key += (model.read(),)
            if key != previous:
                driver = awscli.clidriver.create_clidriver(words)
                loader = driver.session.get_component('data_loader')
                loader.load_data_with_path('endpoints')
                loader.load_data('partitions')
                previous = key
            index = 0
            while index < len(words) and words[index] in ('--endpoint-url', '--region', '--profile'):
                index += 2
            if index < len(words):
                service = driver.subcommand_table.get(words[index])
                if isinstance(service, awscli.clidriver.ServiceCommand):
                    operation = service.subcommand_table.get(words[index + 1]) if index + 1 < len(words) else None
                    if isinstance(operation, awscli.clidriver.ServiceOperation):
                        _ = operation.arg_table, operation.subcommand_table
                    name = service.service_model.service_name
                elif words[index] == 's3':
                    name = 's3'
                else:
                    name = None
                if name:
                    loader.load_service_model(name, 'service-2')
                    try:
                        loader.load_service_model(name, 'endpoint-rule-set-1')
                    except UnknownServiceError:
                        pass
            # Keep the collector in each child from copying the parent's model pages.
            gc.freeze()
        if len(os.listdir('/proc/self/task')) != 1:
            raise RuntimeError('Cannot fork a CLI with active threads')
        result.seek(0)
        result.truncate()
        pid = os.fork()
        if pid:
            code = host['_wait'](pid, request['timeout'])
            result.seek(0)
            if code is None:
                reply = json.dumps({'timeout': True})
            else:
                reply = result.read() if code == 0 else ''
                if not reply:
                    reply = json.dumps({'returncode': 1, 'stderr': 'CLI child failed'})
            print(reply, file=replies, flush=True)
            continue
        requests.close()
        replies.close()
        for value in paths_from_home:
            value.put(home, os.environ['HOME'])
        host['_start_logging']()
    errors = io.StringIO()
    with open(os.devnull) as empty, redirect_stdout(io.StringIO()), redirect_stderr(errors):
        sys.stdin = empty
        try:
            if driver is None:
                status = awscli.clidriver.main()
            else:
                with awscli.clidriver.start_as_current_context():
                    status = awscli.clidriver.AWSCLIEntryPoint(driver).main(words)
        except SystemExit as stop:
            status = stop.code if isinstance(stop.code, int) else 0 if stop.code is None else 1
    reply = json.dumps({'returncode': status, 'stderr': errors.getvalue()})
    if linux:
        result.write(reply)
        result.flush()
        os._exit(0)
    print(reply, file=replies, flush=True)
'''


class CliDriver:
    """One interpreter of the installed CLI that runs prepared calls one after another."""

    def __init__(self, binary: str, folder: Path) -> None:
        program = Path(os.path.realpath(binary)).with_name('.aws-wrapped')
        self.python: str = program.read_text().splitlines()[0].removeprefix('#!').strip()
        self.program: Path = program
        self.script: Path = folder / 'cli_driver.py'
        if not self.script.exists():
            _ = self.script.write_text(CLI_DRIVER)
        self.start()

    @staticmethod
    def available(binary: str) -> bool:
        """The installed CLI is a wrapped Python program, as the nix package gives it."""
        program = Path(os.path.realpath(binary)).with_name('.aws-wrapped')
        try:
            text = program.read_text()
        except OSError:
            return False
        return text.startswith('#!') and 'python' in text.splitlines()[0] and 'import awscli.clidriver' in text

    def start(self) -> None:
        # The CLI wrapper removes these before it starts the program.
        environment = {name: value for name, value in os.environ.items() if name not in ('PYTHONPATH', 'NIX_PYTHONPATH')}
        with ExitStack() as scope, ExitStack() as child_ends:
            requests, request_end = os.pipe()
            _ = child_ends.callback(os.close, requests)
            self.requests: io.TextIOWrapper = scope.enter_context(os.fdopen(request_end, 'w'))
            reply_end, replies = os.pipe()
            _ = child_ends.callback(os.close, replies)
            self.replies: io.TextIOWrapper = scope.enter_context(os.fdopen(reply_end))
            self.process: process_supervisor.ManagedProcess[bytes] = scope.enter_context(process_supervisor.launch(
                [self.python, str(self.script), str(self.program), str(requests), str(replies),
                 str(SOURCE / "aws_cli_host_test_support.py")],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                pass_fds=(requests, replies), env={**environment, 'HOME': str(self.script.parent)}))
            self.scope: ExitStack = scope.pop_all()

    def run(self, words: list[str], environment: dict[str, str]) -> CliReply | CliTimedOut:
        """Run one call with the CLI words after the program name."""
        _ = self.requests.write(json.dumps({'words': words, 'environment': environment, 'timeout': CLI_TIME_LIMIT_S}) + '\n')
        self.requests.flush()
        ready, _, _ = select.select([self.replies], [], [], CLI_TIME_LIMIT_S)
        line = self.replies.readline() if ready else ''
        if not line:
            self.close()
            self.start()
            return CLI_TIMED_OUT if not ready else CliReply(1, 'the CLI driver stopped')
        reply = cast(dict[str, object], json.loads(line))
        if reply.get('timeout'):
            self.close()
            self.start()
            return CLI_TIMED_OUT
        return CliReply(cast(int, reply['returncode']), cast(str, reply['stderr']))

    def cpu_seconds(self) -> tuple[float, float]:
        if sys.platform != 'linux':
            return 0.0, 0.0
        _ = self.requests.write('null\n')
        self.requests.flush()
        parent, children = cast(list[float], json.loads(self.replies.readline()))
        return parent, children

    def close(self) -> None:
        # The outer deadline can expire before the driver reaps its child.
        try:
            self.process.send_group_signal(signal.SIGKILL)
        finally:
            self.scope.close()


def replay_batch(binary: str, root: Path, endpoint: str, items: list[tuple[int, CliCommand]]
                 ) -> tuple[list[str], float, float]:
    with tempfile.TemporaryDirectory(dir=root) as folder:
        driver = CliDriver(binary, Path(folder))
        try:
            verdicts: list[str] = []
            for item in items:
                call = prepare_call(binary, root, endpoint, item)
                reply = driver.run(call.arguments[1:], call.environment)
                verdicts.append(cli_verdict(item[1], endpoint, reply))
            return verdicts, *driver.cpu_seconds()
        finally:
            driver.close()


def scenario_names() -> list[str]:
    return [f'scripts.aws_target.{fixture}.{name}' for fixture, scenario in SCENARIOS.items() for name in scenario]


def fixture_commands(root: Path, endpoint: str, path: str, name: str) -> dict[CliCommand, set[CallSite]]:
    with tempfile.TemporaryDirectory(dir=root) as folder:
        collection = CommandCollection(Path(folder))
        run_fixtures([name], collection, endpoint, path)
        return collection.commands


@contextmanager
def closed_endpoint() -> Generator[tuple[str, int]]:
    with socket.socket() as closed:
        closed.bind(('127.0.0.1', 0))
        yield cast(tuple[str, int], closed.getsockname())


class RealAwsCliTests(unittest.TestCase):
    def test_scanner_finds_nested_alias_and_both_helper_call_sites(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            example = root / 'nested' / 'example.py'
            example.parent.mkdir()
            _ = example.write_text(
                'def helper(api, operation):\n'
                + '    alias = api.call\n'
                + '    return alias(operation)\n'
                + 'helper(api, "start-instances")\n'
                + 'helper(api, "start-instances")\n')
            self.assertEqual(source_calls(root), {CallSite('nested/example.py', line, column)
                             for line, column in ((3, 11), (4, 0), (5, 0))})

    def test_deduplication_preserves_parser_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            collection = CommandCollection(root)
            for timestamp in ('2026-01-01T00:00:00Z', 'bad-timestamp'):
                collection.collect(('aws', 'ec2', 'describe-spot-price-history', '--start-time', timestamp))
            path = root / 'input.json'
            for key in ('FIXTUREKEY0000000000', 'FIXTUREKEY0000000000', 'short'):
                _ = path.write_text('{"AccessKeyId":"' + key + '"}')
                collection.collect(('aws', 'iam', 'delete-access-key', '--cli-input-json', 'file://' + str(path)))
            self.assertEqual(len(collection.commands), 4)

    def test_replay_preserves_file_path_spelling(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            fixture = root / 'fixture'
            fixture.mkdir()
            path = fixture / 'input.json'
            contents = b'{"AccessKeyId":"FIXTUREKEY0000000000"}'
            _ = path.write_bytes(contents)
            collection = CommandCollection(fixture)
            endpoint = 'http://127.0.0.1:0'
            spellings = [(scheme, slash) for scheme in ('file://', 'fileb://') for slash in ('', '/')]
            for scheme, slash in spellings:
                collection.collect(('aws', 'iam', 'delete-access-key', '--cli-input-json=' + scheme + str(path) + slash))
            self.assertEqual(len(collection.commands), 4)
            for index, (command, (scheme, slash)) in enumerate(zip(collection.commands, spellings, strict=True)):
                replay_path = root / f'call-{index}' / path.name
                with mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess(
                        [], 255, '', f'Could not connect to the endpoint URL: "{endpoint}"')) as run:
                    self.assertEqual(validate('/bin/aws', root, endpoint, (index, command)), '')
                    run.assert_called_once()
                    replayed = cast(Sequence[str], run.call_args.args[0])
                    self.assertIn('--cli-input-json=' + scheme + str(replay_path) + slash, replayed)
                    self.assertEqual(replay_path.read_bytes(), contents)

    def test_collection_refuses_the_default_executor_and_files_outside_the_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            collection = CommandCollection(Path(folder))
            collection.fixture = 'fixture-without-fake'
            def missing_fake() -> None:
                self.assertEqual(os.environ['AWS_ACCESS_KEY_ID'], 'AKIAFAKEFAKEFAKE')
                self.assertEqual(os.environ['AWS_ENDPOINT_URL'], 'http://127.0.0.1:0')
                self.assertEqual(os.environ['AWS_EC2_METADATA_DISABLED'], 'true')
                self.assertEqual(Path(os.environ['AWS_CONFIG_FILE']).parent, collection.root)
                self.assertEqual(Path(os.environ['AWS_SHARED_CREDENTIALS_FILE']).parent, collection.root)
                self.assertNotIn('AWS_PROFILE', os.environ)
                with self.assertRaisesRegex(AssertionError, 'AWS command has no fixture executor'):
                    _ = AwsCli('fixture', 'us-east-1', 1).call('get-caller-identity', service='sts')

            with (mock.patch.dict(os.environ, {'AWS_PROFILE': 'ambient'}),
                  mock.patch.object(unittest.TestLoader, 'loadTestsFromName',
                                    return_value=unittest.TestSuite([unittest.FunctionTestCase(missing_fake)]))):
                with self.assertRaisesRegex(AssertionError, 'fixture-without-fake: AWS command has no fixture executor'):
                    run_fixtures(['fixture-without-fake'], collection, 'http://127.0.0.1:0', folder)
            with mock.patch.object(Path, 'read_bytes') as read:
                with self.assertRaisesRegex(AssertionError, 'outside the fixture directory'):
                    collection.collect(('aws', 'iam', 'delete-access-key', '--cli-input-json', 'file:///outside.json'))
                read.assert_not_called()

    def test_process_guard_refuses_aws_outside_the_fake(self) -> None:
        def check_output() -> None:
            _ = subprocess.check_output(['/outside/bin/aws', 'sts', 'get-caller-identity'])

        def popen() -> None:
            with subprocess.Popen(args=['aws', 'sts', 'get-caller-identity']):
                self.fail('Started AWS')

        def override_executable() -> None:
            with subprocess.Popen(['other', 'sts', 'get-caller-identity'], executable='/outside/bin/aws'):
                self.fail('Started AWS with an executable override')

        def shell_string() -> None:
            _ = subprocess.call('true && "/outside/bin/aws" sts get-caller-identity', shell=True)

        def shell_arguments() -> None:
            _ = subprocess.call(['sh', '-c', 'a\\ws sts get-caller-identity'])

        for fixture in (check_output, popen, override_executable, shell_string, shell_arguments):
            name = fixture.__name__
            with (self.subTest(name=name), tempfile.TemporaryDirectory() as folder,
                  mock.patch.object(subprocess.Popen, '_execute_child',
                                    side_effect=AssertionError('A process passed the guard')) as start,
                  mock.patch.object(unittest.TestLoader, 'loadTestsFromName',
                                    return_value=unittest.TestSuite([unittest.FunctionTestCase(fixture)]))):
                with self.assertRaisesRegex(AssertionError, f'{name}: AWS (?:shell )?command has no fixture executor'):
                    run_fixtures([name], CommandCollection(Path(folder)), 'http://127.0.0.1:0', folder)
                start.assert_not_called()

    def test_collection_checks_joined_binary_and_relative_file_references(self) -> None:
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(Path, 'read_bytes') as read:
            collection = CommandCollection(Path(folder))
            collection.fixture = 'file-fixture'
            cases = (
                ('iam', 'delete-access-key', '--cli-input-json=file:///outside.json'),
                ('iam', 'delete-access-key', '--cli-input-json=fileb:///outside.json'),
                ('iam', 'delete-access-key', '--cli-input-json', 'file://relative.json'),
                ('s3api', 'put-object', '--body=relative.txt'),
                ('s3api', 'get-object', '--bucket', 'fixture', '--key', 'result', '--range', 'bytes=0-100',
                 'relative.txt', '--output', 'json'),
                ('s3', 'cp', 'relative.txt', 's3://fixture/result'),
            )
            for words in cases:
                with self.subTest(words=words):
                    with self.assertRaisesRegex(AssertionError, 'file-fixture: .*outside the fixture directory'):
                        collection.collect(('aws', *words))
            with self.assertRaisesRegex(AssertionError, 'file-fixture: Cannot classify .*file reference'):
                collection.collect(('aws', 'ec2', 'run-instances', '--block-device-mappings',
                                    'DeviceName@=file:///outside.txt'))
            read.assert_not_called()

    def test_skipped_fixture_fails_collection(self) -> None:
        class SkippedFixture(unittest.TestCase):
            def runTest(self) -> None:
                self.skipTest('fixture skip')
        with (tempfile.TemporaryDirectory() as folder,
              mock.patch.object(unittest.TestLoader, 'loadTestsFromName',
                                return_value=unittest.TestSuite([SkippedFixture()]))):
            with self.assertRaisesRegex(AssertionError, 'skip-fixture: fixture failed or skipped'):
                run_fixtures(['skip-fixture'], CommandCollection(Path(folder)),
                             'http://127.0.0.1:0', os.environ['PATH'])

    def test_bound_endpoint_refuses_connections(self) -> None:
        with socket.socket() as second:
            with closed_endpoint() as address, socket.socket() as client:
                with self.assertRaises(OSError) as error:
                    second.bind(address)
                self.assertEqual(error.exception.errno, errno.EADDRINUSE)
                self.assertEqual(client.connect_ex(address), errno.ECONNREFUSED)
            second.bind(address)

    def test_endpoint_override_cannot_bypass_the_closed_proxy(self) -> None:
        binary = shutil.which('aws')
        if binary is None:
            self.skipTest('The aws binary is absent')
        with tempfile.TemporaryDirectory() as folder, closed_endpoint() as address:
            root = Path(folder)
            endpoint = f'http://{address[0]}:{address[1]}'
            collection = CommandCollection(root)
            for option in ('--endpoint-url', '--endpoint-ur'):
                collection.collect(('aws', '--region', 'us-east-1', 'sts', 'get-caller-identity',
                                    option, 'https://example.invalid'))
            source = root / 'source.txt'
            source.touch()
            collection.collect(('aws', '--region', 'us-east-1', 's3', 'cp', str(source), 's3://fixture/source.txt',
                                '--endpoint-url', 'https://example.invalid', '--only-show-errors'))
            for index, command in enumerate(collection.commands):
                with self.subTest(operation=command.operation, arguments=command.arguments):
                    self.assertEqual(validate(binary, root, endpoint, (index, command)), '')

    def test_cli_host_gives_the_result_of_a_new_cli_process(self) -> None:
        binary = shutil.which('aws')
        if binary is None:
            self.skipTest('The aws binary is absent')
        with tempfile.TemporaryDirectory() as folder, closed_endpoint() as address:
            root = Path(folder)
            endpoint = f'http://{address[0]}:{address[1]}'
            work = root / 'work'
            work.mkdir()
            environment = fake_environment(work, endpoint, str(Path(binary).parent) + os.pathsep + os.defpath)
            _ = (work / 'aws-credentials').write_text(
                '[fixture]\naws_access_key_id = AKIAFAKEFAKEFAKE\naws_secret_access_key = fixture-secret\n')
            commands = (['aws', '--profile', 'fixture', 'configure', 'list'],
                        ['aws', '--region', 'us-east-1', 'ec2', 'describe-instances', '--cli-error-format', 'legacy'],
                        ['aws', '--region', 'us-east-1', 'ec2', 'run-instances', '--no-such-option'])
            with AwsCliHosts(root / 'host-home') as hosts:
                for arguments in commands:
                    with self.subTest(arguments=arguments):
                        hosted = hosts.run(arguments, environment)
                        real = run_command(arguments, environment)
                        self.assertEqual((hosted.returncode, hosted.stdout, hosted.stderr),
                                         (real.returncode, real.stdout, real.stderr))
                # On Linux a host runs the commands; elsewhere each command is a new process.
                self.assertEqual(len(hosts.hosts), int(sys.platform == 'linux'))

    def driver_binary(self) -> str:
        binary = shutil.which('aws')
        if binary is None or not CliDriver.available(binary):
            self.skipTest('The aws binary is absent or is not a wrapped Python program')
        return binary

    def test_cli_driver_gives_the_exit_and_errors_of_a_new_cli_process(self) -> None:
        binary = self.driver_binary()
        with tempfile.TemporaryDirectory() as folder, closed_endpoint() as address:
            root = Path(folder)
            endpoint = f'http://{address[0]}:{address[1]}'
            environment = fake_environment(root, endpoint, str(Path(binary).parent) + os.pathsep + os.defpath)
            _ = (root / 'aws-credentials').write_text(
                f'[fixture]\naws_access_key_id = {environment["AWS_ACCESS_KEY_ID"]}\n'
                + f'aws_secret_access_key = {environment["AWS_SECRET_ACCESS_KEY"]}\n')
            if sys.platform == 'linux':
                # Fail one child after it writes a valid result. The next command must get its own reply.
                _ = (root / 'cli_driver.py').write_text('''import os
normal_exit = os._exit
def finish(status):
    normal_exit(1 if os.environ.get('FAIL_CLI_CHILD') else status)
os._exit = finish
''' + CLI_DRIVER)
            driver = CliDriver(binary, root)
            self.addCleanup(driver.close)
            self.assertEqual(os.getpgid(driver.process.pid), driver.process.pid)
            if sys.platform == 'linux':
                failed = driver.run(['--profile', 'fixture', 'configure', 'list'], environment | {'FAIL_CLI_CHILD': '1'})
                self.assertEqual(failed, CliReply(1, 'CLI child failed'))
            commands = (['aws', '--profile', 'fixture', 'configure', 'list'],
                        ['aws', '--region', 'us-east-1', 'ec2', 'describe-instances', '--cli-error-format', 'legacy'],
                        ['aws', '--region', 'us-east-1', 'ec2', 'run-instances', '--no-such-option'])
            exits: list[int] = []
            for arguments in commands:
                with self.subTest(arguments=arguments):
                    real = run_command(arguments, environment)
                    exits.append(real.returncode)
                    self.assertEqual(driver.run(arguments[1:], environment), CliReply(real.returncode, real.stderr))
            # The last command is the parse error case.
            self.assertEqual(exits[-1], 252)

    def test_cli_driver_call_sees_only_its_own_data_path_model(self) -> None:
        binary = self.driver_binary()
        with tempfile.TemporaryDirectory() as folder, closed_endpoint() as address:
            root = Path(folder)
            endpoint = f'http://{address[0]}:{address[1]}'
            driver = CliDriver(binary, root)
            self.addCleanup(driver.close)

            def call(name: str, member: str, option: str) -> CliReply | CliTimedOut:
                """Run one call with a model that adds member; check it against a new CLI process."""
                work = root / name
                model = work / MODEL
                model.parent.mkdir(parents=True)
                _ = model.write_text(json.dumps({'merge': {'shapes': {
                    'SimulatePrincipalPolicyRequest': {'members': {member: {'shape': 'FixtureListType'}}},
                    'FixtureListType': {'type': 'list', 'member': {'shape': 'FixtureIdentifier'}},
                    'FixtureIdentifier': {'type': 'structure', 'members': {'PolicyArn': {'shape': 'arnType'}}},
                }}}))
                environment = fake_environment(work, endpoint, str(Path(binary).parent) + os.pathsep + os.defpath)
                environment['AWS_DATA_PATH'] = str(work)
                arguments = ['aws', '--region', 'us-east-1', 'iam', 'simulate-principal-policy',
                             '--policy-source-arn', 'arn:fixture:iam::user/fixture', '--action-names', 'sts:GetCallerIdentity',
                             option, 'PolicyArn=arn:fixture:iam::policy/fixture']
                reply = driver.run(arguments[1:], environment)
                real = run_command(arguments, environment)
                self.assertEqual(reply, CliReply(real.returncode, real.stderr))
                return reply

            first = call('first', 'PolicyExclusionList', '--policy-exclusion-list')
            # The second model has no PolicyExclusionList, so the option of the first model is unknown.
            second = call('second', 'PolicyIgnoreList', '--policy-exclusion-list')
            third = call('third', 'PolicyIgnoreList', '--policy-ignore-list')
            replies = [reply for reply in (first, second, third) if isinstance(reply, CliReply)]
            self.assertEqual([reply.returncode == 252 for reply in replies], [False, True, False])
            self.assertIn('--policy-exclusion-list', replies[1].stderr)

    def test_fixture_commands_pass_the_real_aws_cli_parser(self) -> None:
        binary = shutil.which('aws')
        if binary is None:
            self.skipTest('The aws binary is absent')
        started = time.monotonic()
        with tempfile.TemporaryDirectory() as folder, closed_endpoint() as address:
            endpoint = f'http://{address[0]}:{address[1]}'
            root = Path(folder)
            expected = source_calls()
            origins: dict[CliCommand, set[CallSite]] = {}
            before = os.times()
            # Linux workers share imports by fork. Other systems use spawn because macOS can start threads during imports.
            if sys.platform == 'linux':
                # Some fixture modules set account variables when they load. The later tests must not get them.
                with mock.patch.dict(os.environ):
                    for module in dict.fromkeys(key.rsplit('.', 1)[0] for key in SCENARIOS):
                        _ = import_module(f'scripts.aws_target.{module}')
                context = get_context('fork')
            else:
                context = get_context('spawn')
            with ProcessPoolExecutor(max_workers=2, mp_context=context) as fixtures:
                jobs = [fixtures.submit(fixture_commands, root, endpoint, os.environ['PATH'], name)
                        for name in scenario_names()]
                for job in jobs:
                    for command, sites in job.result().items():
                        origins.setdefault(command, set()).update(sites)
            covered = {site for sites in origins.values() for site in sites}
            missing = sorted(expected - covered)
            if missing:
                self.fail('Uncovered AWS call sites:\n' + '\n'.join(map(str, missing)))
            collected = time.monotonic()
            after = os.times()
            fixture_cpu = after.children_user + after.children_system - before.children_user - before.children_system
            if sys.platform == 'linux':
                fixture_cpu += after.user + after.system - before.user - before.system
            # Group calls with the same credentials so the driver can keep the command tables.
            def replay_order(command: CliCommand) -> tuple[str, Operation]:
                words = command.arguments
                profile = words[words.index('--profile') + 1] if '--profile' in words else ''
                return profile, command.operation

            commands = sorted(origins, key=replay_order)
            parent_cpu = child_cpu = 0.0
            if CliDriver.available(binary):
                # Contiguous batches keep commands for the same service together.
                items = list(enumerate(commands))
                size = max(1, (len(items) + 3) // 4)
                verdicts: list[str] = []
                with ThreadPoolExecutor(max_workers=4) as replays:
                    batches = [replays.submit(replay_batch, binary, root, endpoint, items[start:start + size])
                               for start in range(0, len(items), size)]
                    for batch in batches:
                        results, parent, children = batch.result()
                        verdicts.extend(results)
                        parent_cpu += parent
                        child_cpu += children
            else:
                with ThreadPoolExecutor(max_workers=32) as replays:
                    runs = [replays.submit(validate, binary, root, endpoint, item) for item in enumerate(commands)]
                    verdicts = [run.result() for run in runs]
            errors: list[str] = []
            for command, error in zip(commands, verdicts, strict=True):
                if error:
                    sites = ', '.join(map(str, sorted(origins[command] & expected)))
                    errors.append(f'{error} [{sites}]')
        finished = os.times()
        replay_cpu = finished.children_user + finished.children_system - after.children_user - after.children_system
        operations = {command.operation for command in commands}
        print(f'Real AWS CLI: {len(commands)} argument lists, {len(expected)} call sites, '
              + f'{len(operations)} operation pairs, {time.monotonic() - started:.1f} s '
              + f'({collected - started:.1f} s collection, {fixture_cpu:.1f} fixture CPU s, {replay_cpu:.1f} replay CPU s, '
              + f'{parent_cpu:.1f} driver CPU s, {child_cpu:.1f} child CPU s)', flush=True)
        self.assertEqual(list(dict.fromkeys(errors)), [])
