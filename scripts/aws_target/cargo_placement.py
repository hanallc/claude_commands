"""Admit cargo-liner merge tests and send one test to one CPU box."""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import re
import sys
import time

from scripts.aws_target import config, gate_source, key_refusal, ledger
from scripts.aws_target.gpu_command_policy import nextest_name_filters
from scripts.build_queue import placement
from scripts.build_targets import target_config
from scripts.lib import conf
from scripts.mac_test import eligibility


def cargo_slots(registry: conf.ConfigRead) -> int:
    return target_config.lane_count(target_config.enabled_lane_limit(registry, 'cargo-aws', 'cargo-liner'))


def cargo_policy(repository: eligibility.RepositoryIdentity, kind: str, command: tuple[str, ...], *,
                 merge_test: bool) -> placement.AllowedHost | placement.FixedExclusion:
    if (not isinstance(repository, eligibility.KnownRepository)
            or target_config.lane_repository_name(repository.policy_name) != 'cargo-liner'):
        return placement.FixedExclusion('Only cargo-liner can use this target')
    if not merge_test:
        return placement.FixedExclusion('This target requires a merge test')
    if kind != 'test' or command[:3] != ('cargo', 'nextest', 'run'):
        return placement.FixedExclusion('This target requires a direct cargo nextest run test')
    try:
        _ = nextest_name_filters(command[3:])
        if not cargo_slots(conf.read('build_targets')):
            return placement.FixedExclusion('The Cargo lane is closed')
    except (conf.Unusable, ValueError) as error:
        return placement.FixedExclusion(str(error))
    if isinstance(key_refusal.read(target_config.ssh_target_state_directory('aws')), key_refusal.KeyRefused):
        return placement.FixedExclusion(key_refusal.REFUSED_REASON)
    return placement.AllowedHost()


def controller_unit(claim: str) -> str:
    from scripts.aws_target import cloud_gate_run

    if not re.fullmatch('[0-9a-f]{32}', claim):
        raise ValueError('Invalid Cargo claim')
    return cloud_gate_run.gate_unit(config.gpu_trial_root() / claim)


def saved_exit(assignment: placement.PlacementAssignment) -> int | None:
    """Read the verdict for this assignment if its runner died before it reported."""
    from scripts.aws_target import cargo_box, cloud_gate
    from scripts.build_queue import execution_identity

    if assignment.destination.target != 'cargo-aws':
        return None
    claim = execution_identity.assigned_claim_id(assignment.episode, assignment.attempt)
    folder = config.gpu_trial_root() / claim
    try:
        task = cloud_gate.read(folder / 'request.json')
        if task.get('placement_claim') != claim or task.get('attempt') != claim or task.get('task') != 'cargo':
            return None
        result = cargo_box.read_result(cloud_gate.read(folder / cloud_gate.RESULT_FILE), task)
        if not isinstance(result, cargo_box.NotRun):
            return ledger.nonnegative_integer(result.report, 'exit_code')
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return None


def run(repo: Path, commit: str, arguments: tuple[str, ...], environment: Mapping[str, str],
        claim: str, sidecar: str) -> int:
    from scripts.aws_target import cargo_box, cloud_gate, cloud_gate_run

    directory = target_config.ssh_target_state_directory('aws')
    if isinstance(key_refusal.read(directory), key_refusal.KeyRefused):
        raise ValueError(key_refusal.REFUSED_REASON)
    account = config.account_settings_path()
    deployment = config.gate_deployment(directory / 'gate-deployment.json', conf.read(account).text('region'))
    if not isinstance(gate_source.deployment_source(deployment), gate_source.CurrentFilesSource):
        raise ValueError('The Cargo box requires a current-files deployment')
    folder = config.gpu_trial_root() / claim
    folder.mkdir(parents=True)
    values = cloud_gate.settings()
    request = cargo_box.request(repo, commit, folder, arguments, environment)
    request.update(placement_claim=claim, expires=int(time.time()) + values.whole('lifetime_minutes') * 60,
                   module_time_limit_s=values.number('module_time_limit_s'))
    cloud_gate.save(folder / 'request.json', request)
    cloud_gate.save(folder / 'deployment.json', deployment)
    unit = controller_unit(claim)
    timeout = cloud_gate.controller_stop_timeout(values)
    command = cloud_gate_run.gate_attempt_command('--worker', folder, directory,
        Path(sidecar) if sidecar else folder / 'progress', stop_timeout=timeout)
    fault = ""
    try:
        status = cloud_gate_run.run_gate_controller(command, unit, folder, timeout, cloud_gate_run.run_user_service)
    except OSError as error:
        fault = str(error)
        status = 1
    saved = folder / cloud_gate.RESULT_FILE
    if saved.is_file():
        row = cloud_gate.read(saved)
        result = cargo_box.read_result(row, request)
        if fault:
            print(f'Cargo cleanup warning: {fault}', file=sys.stderr, flush=True)
        if row.get('log_error'):
            print('The final Cargo log upload failed.', file=sys.stderr, flush=True)
    else:
        if fault:
            raise ValueError(fault)
        if status and not (folder / 'outcome.json').exists():
            raise ValueError(f'The Cargo worker stopped with exit {status}')
        result = cargo_box.outcome(folder, request, cloud_gate.read(folder / 'outcome.json'))
    log = folder / 'gate.log'
    try:
        if log.is_file():
            print(log.read_text(errors='replace'), end='', flush=True)
    except OSError as error:
        print(f'Cannot read the Cargo log: {error}', file=sys.stderr, flush=True)
    if isinstance(result, cargo_box.NotRun):
        raise ValueError(result.reason)
    for crate, counts in ledger.mapping(result.report['crates']).items():
        print(f"{crate}: {ledger.nonnegative_integer(ledger.mapping(counts), 'passed')} passed", flush=True)
    return ledger.nonnegative_integer(result.report, 'exit_code')
