"""Read the AWS launch state from the launch journal rows: working, refused or no evidence.

The AWS page and the machine watch share these rules. This module imports no page code, so a watch pass stays small.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence, Set
from enum import Enum, StrEnum
from typing import Literal, NotRequired, TypedDict


class NormalLaunchRefusal(StrEnum):
    PRICE = 'SpotMaxPriceTooLow'
    SPOT_QUOTA = 'MaxSpotInstanceCountExceeded'
    VCPU_QUOTA = 'VcpuLimitExceeded'
    INSTANCE_CAPACITY = 'InsufficientInstanceCapacity'
    SPOT_CAPACITY = 'InsufficientSpotCapacity'


class OtherLaunchRefusal(StrEnum):
    UNKNOWN = 'unknown code'
    BLOCKED = 'Blocked'
    AUTH_FAILURE = 'AuthFailure'
    INVALID_CLIENT_TOKEN = 'InvalidClientTokenId'
    UNRECOGNIZED_CLIENT = 'UnrecognizedClientException'
    BAD_SIGNATURE = 'SignatureDoesNotMatch'
    EXPIRED_TOKEN = 'ExpiredToken'
    EXPIRED_TOKEN_EXCEPTION = 'ExpiredTokenException'
    UNAUTHORIZED_OPERATION = 'UnauthorizedOperation'
    ACCESS_DENIED = 'AccessDenied'
    ACCESS_DENIED_EXCEPTION = 'AccessDeniedException'
    UNSUPPORTED = 'Unsupported'
    INVALID_INSTANCE_TYPE = 'InvalidInstanceType'
    INSTANCE_TYPE_NOT_FOUND = 'InvalidInstanceType.NotFound'
    REQUEST_LIMIT = 'RequestLimitExceeded'
    REQUEST_TIMEOUT = 'RequestTimeout'
    SERVICE_UNAVAILABLE = 'ServiceUnavailable'
    INTERNAL_ERROR = 'InternalError'
    INTERNAL_FAILURE = 'InternalFailure'
    SERVER_INTERNAL = 'ServerInternal'
    UNAVAILABLE = 'Unavailable'


LAUNCH_REFUSAL_REASONS = {
    OtherLaunchRefusal.BLOCKED: 'The account is blocked.',
    OtherLaunchRefusal.AUTH_FAILURE: 'AWS could not authenticate the launch credentials.',
    OtherLaunchRefusal.INVALID_CLIENT_TOKEN: 'AWS rejected the launch credentials.',
    OtherLaunchRefusal.UNRECOGNIZED_CLIENT: 'AWS rejected the launch credentials.',
    OtherLaunchRefusal.BAD_SIGNATURE: 'AWS rejected the request signature.',
    OtherLaunchRefusal.EXPIRED_TOKEN: 'The launch credentials expired.',
    OtherLaunchRefusal.EXPIRED_TOKEN_EXCEPTION: 'The launch credentials expired.',
}


LAUNCH_REQUEST_RESULTS = ('launched', 'refused')


class LaunchRowEvidence(Enum):
    LAUNCHED = 'launched'
    NO_ATTEMPT = 'no attempt'


def classify_launch_row(
    row: Mapping[str, object], requested_attempts: Set[str],
) -> LaunchRowEvidence | NormalLaunchRefusal | OtherLaunchRefusal:
    """A fallback counts only when its ID identifies an attempt without a launch request."""
    result = row.get('result')
    match result:
        case 'launched':
            return LaunchRowEvidence.LAUNCHED
        case 'refused' | 'fallback':
            if result == 'fallback':
                attempt = row.get('attempt')
                if not isinstance(attempt, str) or not attempt or attempt in requested_attempts:
                    return LaunchRowEvidence.NO_ATTEMPT
            code = row.get('error_code')
            if code in NormalLaunchRefusal:
                return NormalLaunchRefusal(code)
            if code in OtherLaunchRefusal:
                return OtherLaunchRefusal(code)
            # A fallback can contain a local reason, such as the end of a capacity search.
            return OtherLaunchRefusal.UNKNOWN if result == 'refused' else LaunchRowEvidence.NO_ATTEMPT
        case 'finished':
            return LaunchRowEvidence.NO_ATTEMPT
        case _:
            return LaunchRowEvidence.NO_ATTEMPT


class NoLaunchEvidence(TypedDict):
    kind: Literal['no-evidence']


class LaunchesWorking(TypedDict):
    kind: Literal['working']
    last_good_at: float
    latest_attempt_at: float


class LaunchesRefused(TypedDict):
    kind: Literal['refused']
    code: OtherLaunchRefusal
    reason: str
    first_at: float
    latest_attempt_at: float
    count: int
    last_good_at: NotRequired[float]


def launch_requests(records: Sequence[Mapping[str, object]]) -> Set[str]:
    """Name the attempts with a launch request row."""
    return {attempt for row in records if row.get('result') in LAUNCH_REQUEST_RESULTS
            and isinstance(attempt := row.get('attempt'), str) and attempt}


def launch_evidence(records: Sequence[Mapping[str, object]], requested_attempts: Set[str]
                    ) -> NoLaunchEvidence | LaunchesWorking | LaunchesRefused:
    """Read the rows newest first. The newest good launch ends the read; the refusals after it are the current run.

    The records must hold every row from the newest good launch on. requested_attempts names every attempt with a
    launch request row anywhere in the journal. A capacity or price refusal does not end the run. The run starts at
    its oldest refusal and shows the newest code.
    """
    latest_attempt_at: float | None = None
    last_good_at: float | None = None
    refusals: list[tuple[float, OtherLaunchRefusal, object]] = []
    for row in reversed(sorted(records, key=lambda row: float(str(row['time'])))):
        evidence = classify_launch_row(row, requested_attempts)
        if evidence is LaunchRowEvidence.NO_ATTEMPT:
            continue
        at = float(str(row['time']))
        if latest_attempt_at is None:
            latest_attempt_at = at
        if evidence is LaunchRowEvidence.LAUNCHED:
            last_good_at = at
            break
        if isinstance(evidence, OtherLaunchRefusal):
            refusals.append((at, evidence, row.get('attempt')))
    if latest_attempt_at is None:
        return {'kind': 'no-evidence'}
    if not refusals:
        if last_good_at is None:
            return {'kind': 'no-evidence'}
        return {'kind': 'working', 'last_good_at': last_good_at, 'latest_attempt_at': latest_attempt_at}
    # One attempt with several refusal rows counts once. A row without an attempt ID counts by itself.
    named = {attempt for _, _, attempt in refusals if isinstance(attempt, str) and attempt}
    count = len(named) + sum(not (isinstance(attempt, str) and attempt) for _, _, attempt in refusals)
    code = refusals[0][1]
    refused: LaunchesRefused = {
        'kind': 'refused', 'code': code, 'latest_attempt_at': latest_attempt_at,
        'reason': LAUNCH_REFUSAL_REASONS.get(code, 'The launch could not proceed.'),
        'first_at': refusals[-1][0], 'count': count,
    }
    if last_good_at is not None:
        refused['last_good_at'] = last_good_at
    return refused
