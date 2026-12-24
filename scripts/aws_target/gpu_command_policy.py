"""Check the commands that can run on a Hana GPU box."""
from __future__ import annotations

from collections.abc import Sequence
import re


def refuse_gpu_command_overrides(arguments: Sequence[str]) -> None:
    forbidden = {'--fix', '--allow-dirty', '--allow-staged', '--allow-no-vcs', '--broken-code',
                 '--manifest-path', '--config', '--config-file', '--tool-config-file', '--target-dir'}
    if any(argument.partition('=')[0] in forbidden for argument in arguments):
        raise ValueError('Hana refuses repair flags and command path overrides')


def nextest_name_filters(arguments: Sequence[str]) -> list[tuple[str, bool]]:
    """Require a workspace or test selection and return its test name filters."""
    refuse_gpu_command_overrides(arguments)
    selectors_with_values = {'--test', '--bin', '--example', '--bench', '--filterset', '-E'}
    values = selectors_with_values | {
        '--package', '-p', '--exclude', '--features', '-F', '--cargo-profile', '--target',
        '--cargo-message-format', '-Z', '--run-ignored', '--partition', '--platform-filter',
        '--test-threads', '--jobs', '-j', '--retries', '--flaky-result', '--max-fail',
        '--failure-output', '--success-output', '--status-level', '--final-status-level',
        '--show-progress', '--profile', '-P',
    }
    reserved = {
        '--archive-file', '--binaries-metadata', '--cargo-metadata', '--build-jobs', '--unit-graph',
        '--help', '-h', '--version', '-V', '--no-run', '--no-tests', '--list',
        '--message-format', '--message-format-version', '--color', '--no-capture', '--nocapture',
        '--debugger', '--tracer', '--stress-count', '--stress-duration', '--rerun', '-R',
    }
    names: list[tuple[str, bool]] = []
    selected = False
    parts = iter(arguments)
    for argument in parts:
        if argument == '--':
            binary_args = tuple(parts)
            exact = '--exact' in binary_args
            binary_parts = iter(binary_args)
            for word in binary_parts:
                option = word.split('=', 1)[0]
                if option in {'--list', '--help', '-h', '--nocapture', '--no-capture'}:
                    raise ValueError('The Hana GPU run does not accept ' + option)
                if word == '--skip':
                    _ = next(binary_parts, '')
                elif word.strip() and not word.startswith('-'):
                    names.append((word, exact))
            break
        option, separator, value = argument.partition('=')
        if not argument.startswith('-'):
            if argument.strip():
                names.append((argument, False))
            continue
        if not option.startswith('--') and len(option) > 2 and option[:2] in values | reserved:
            option, separator, value = option[:2], '=', argument[2:]
        if argument == '--no-tests=warn':
            continue
        if option in reserved:
            raise ValueError('The Hana GPU run does not accept ' + option)
        selected = selected or argument == '--workspace'
        if option in values:
            if not separator:
                value = next(parts, '')
            if not value.strip() or value.startswith('-'):
                raise ValueError('The Hana GPU run needs a value for ' + option)
            selected = selected or option in selectors_with_values
    if not (selected or names):
        raise ValueError('Supply an explicit nextest test filter')
    return names


# Verify groups the exact package names before it adds a test or GPU filter.
EXACT_PACKAGE = r'package\(=[A-Za-z0-9_-]+\)'
PACKAGE_UNION = rf'\({EXACT_PACKAGE}(?: \| {EXACT_PACKAGE})+\)'


def nextest_allows_empty(arguments: Sequence[str]) -> bool:
    """Allow an empty workspace, package, or GPU group selection."""
    options = arguments[:arguments.index('--')] if '--' in arguments else arguments
    if '--no-tests=warn' not in options or nextest_name_filters(arguments):
        return False
    parts = iter(options)
    named_target = False
    package_scope = False
    for argument in parts:
        option, separator, value = argument.partition('=')
        if option == '--run-ignored':
            return False
        if option == '--test':
            named_target = True
        if argument.startswith('-E') and len(argument) > 2:
            option, separator, value = '-E', '=', argument[2:].removeprefix('=')
        if option in {'-E', '--filterset'}:
            expression = value if separator else next(parts, '')
            package = rf'(?:package\([A-Za-z0-9_-]+\)|{PACKAGE_UNION})'
            group = r'group\([^()]+\)'
            group_selection = rf'(?P<package>{package} & )?(?:not )?\({group}(?: \| {group})*\)'
            if re.fullmatch(package, expression):
                package_scope = True
            elif match := re.fullmatch(group_selection, expression):
                package_scope = package_scope or bool(match['package'])
            else:
                return False
    # A plain package run can include its integration targets in the build scope.
    return not named_target or package_scope
