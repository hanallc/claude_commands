"""The quota request amounts that the user tracks on the AWS page.

The page saves them. Nothing sends them to AWS.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import cast

from scripts.lib.atomic_file import write_locked_atomic

FILE_NAME = 'quota-request-amounts.json'
VERSION = 1
TYPE_GROUPS = ('standard', 'gpu')
REGION = re.compile(r'[a-z]{2}(-[a-z]+)+-[0-9]{1,2}')

type Amounts = dict[str, dict[str, int]]


class AmountsRefused(ValueError):
    """The amounts are not whole vCPU counts for known type groups and region names."""


def empty() -> Amounts:
    return {group: {} for group in TYPE_GROUPS}


def parse(document: object) -> Amounts:
    """Check a saved or posted document and return its amounts."""
    if not isinstance(document, dict):
        raise AmountsRefused('The amounts must be a JSON object.')
    fields = cast(dict[str, object], document)
    if set(fields) != {'version', 'amounts'} or fields['version'] != VERSION:
        raise AmountsRefused(f'The amounts need version {VERSION} and an amounts object.')
    groups = fields['amounts']
    if not isinstance(groups, dict) or set(cast(dict[str, object], groups)) != set(TYPE_GROUPS):
        raise AmountsRefused('The amounts need the standard and gpu groups.')
    amounts = empty()
    for group, rows in cast(dict[str, object], groups).items():
        # The Save request size limit in serve.py bounds the region count.
        if not isinstance(rows, dict):
            raise AmountsRefused('Each group must be an object of regions.')
        for region, vcpus in cast(dict[str, object], rows).items():
            if REGION.fullmatch(region) is None:
                raise AmountsRefused(f'{region!r} is not a region name.')
            if isinstance(vcpus, bool) or not isinstance(vcpus, int) or vcpus < 1:
                raise AmountsRefused('Each amount must be a whole number of vCPUs, 1 or more.')
            amounts[group][region] = vcpus
    return amounts


def read(directory: Path) -> Amounts:
    """Read the saved amounts; a missing file has none."""
    try:
        text = (directory / FILE_NAME).read_text(encoding='utf-8')
    except FileNotFoundError:
        return empty()
    document: object = json.loads(text)  # pyright: ignore[reportAny]
    return parse(document)


def save(directory: Path, document: object) -> Amounts:
    """Replace the saved amounts with a checked document."""
    amounts = parse(document)
    text = json.dumps({'version': VERSION, 'amounts': amounts}, indent=2, sort_keys=True) + '\n'
    write_locked_atomic(directory / FILE_NAME, text)
    return amounts


def configured_directory() -> Path:
    """The AWS state folder that the page reads."""
    from scripts.build_targets.target_config import ssh_target_state_directory
    return ssh_target_state_directory('aws')
