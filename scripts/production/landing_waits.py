"""Report memory waits for pre-merge tests and unit steps."""

from __future__ import annotations

import argparse
import math
from collections.abc import Sequence
from datetime import datetime

from scripts.buildlog import store
from scripts.lint.memory_admit import admission_dir, landing_wait_report


class LandingWaitArguments(argparse.Namespace):
    since: float = 0.0


def landing_wait_since(value: str) -> float:
    try:
        since = float(value)
    except ValueError:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is None:
            raise argparse.ArgumentTypeError("a date requires a UTC offset")
        since = parsed.timestamp()
    if not math.isfinite(since):
        raise argparse.ArgumentTypeError("the time must be finite")
    return since


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--since", type=landing_wait_since, required=True,
                            help="Unix seconds or an ISO 8601 time with a UTC offset")
    args = parser.parse_args(argv, namespace=LandingWaitArguments())
    print(landing_wait_report(admission_dir(store.root()), args.since))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
