"""Track a missing size report and keep one alert active until it recovers."""
from __future__ import annotations

import sys
from dataclasses import dataclass
from threading import Lock
from time import monotonic, time
from typing import Literal

from scripts.alerts import active, registry
from scripts.disks import measure
from scripts.lib import conf


@dataclass(frozen=True)
class UnavailableSizeReport:
    status: Literal[404, 503]
    reason: str
    fault: bool


@dataclass(frozen=True)
class ReportGap:
    began: float


class NoReportGap:
    """A valid report ended the last gap."""


def grace_seconds(settings: conf.ConfigRead) -> int:
    return settings.value(registry.DISKS_REPORT_GRACE_KEY, int, default=0)


class SizeReportWatch:
    def __init__(self, samples: measure.ReportSamples) -> None:
        self._samples: measure.ReportSamples = samples
        self._gap: ReportGap | NoReportGap = NoReportGap()
        self._lock: Lock = Lock()

    def read(self, settings: conf.ConfigRead) -> measure.SizeReport | UnavailableSizeReport:
        """Check the live report and record any change in its fault state."""
        grace = grace_seconds(settings)
        with self._lock:
            now = time()
            number = registry.DISKS_REPORT_ALERT
            outage = active.current(number, now) if grace else None
            try:
                report = self._samples.read(settings, updated_since=int(outage.since) if outage is not None else 0)
            except FileNotFoundError:
                return UnavailableSizeReport(404, "The size report is not available.",
                                             self._missing(grace, now, outage is not None))
            except measure.StaleSizeReport as error:
                return UnavailableSizeReport(503, str(error), True)
            except (OSError, ValueError) as error:
                print(f"disks size report: {error}", file=sys.stderr)
                return UnavailableSizeReport(503, "The size report could not be read.",
                                             self._missing(grace, now, outage is not None))
            self._gap = NoReportGap()
            if outage is not None:
                try:
                    active.clear(number)
                except OSError as error:
                    print(f"disks clear alert: {error}", file=sys.stderr)
            return report

    def _missing(self, grace: int, now: float, alert_exists: bool) -> bool:
        if not grace:
            self._gap = NoReportGap()
            return False
        if alert_exists:
            return True
        elapsed = monotonic()
        if isinstance(self._gap, NoReportGap):
            self._gap = ReportGap(elapsed)
        if elapsed - self._gap.began < grace:
            return False
        try:
            active.record(registry.DISKS_REPORT_ALERT, active.ActiveAlert(
                "No valid size report arrived on natedev before the wait ended.", now,
                "Open the Disks repair steps", "The Disks size report is missing on natedev.",
                "Alerts", registry.DISKS_REPORT_CLEARS,
            ))
        except OSError as error:
            print(f"disks record alert: {error}", file=sys.stderr)
        return True
