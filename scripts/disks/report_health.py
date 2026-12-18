"""Track a missing size report and keep one alert active until it recovers."""
from __future__ import annotations

import sys
from dataclasses import dataclass
from threading import Lock
from time import time
from typing import Literal

from scripts.alerts import active, registry
from scripts.disks import measure
from scripts.lib import conf


@dataclass(frozen=True)
class UnavailableSizeReport:
    status: Literal[404, 503]
    reason: str
    fault: bool


class SizeReportWatch:
    def __init__(self, samples: measure.ReportSamples) -> None:
        self._samples: measure.ReportSamples = samples
        self._lock: Lock = Lock()

    def read(self, settings: conf.ConfigRead) -> measure.SizeReport | UnavailableSizeReport:
        """Check the live report and record any change in its fault state."""
        with self._lock:
            now = time()
            number = registry.DISKS_REPORT_ALERT
            outage = active.current(number, now)
            if settings.value("tonnage_file", str, default=None, allow_blank=True) is None:
                if outage is not None:
                    self._clear()
                return UnavailableSizeReport(404, "This host has no size report setting.", False)
            try:
                report = self._samples.read(settings, updated_since=int(outage.since) if outage is not None else 0)
            except FileNotFoundError:
                return UnavailableSizeReport(404, "The size report is not available.",
                                             self._missing(now, outage is not None))
            except measure.StaleSizeReport as error:
                return UnavailableSizeReport(503, str(error), True)
            except (OSError, ValueError) as error:
                print(f"disks size report: {error}", file=sys.stderr)
                return UnavailableSizeReport(503, "The size report could not be read.",
                                             self._missing(now, outage is not None))
            if outage is not None:
                self._clear()
            return report

    def _clear(self) -> None:
        try:
            active.clear(registry.DISKS_REPORT_ALERT)
        except OSError as error:
            print(f"disks clear alert: {error}", file=sys.stderr)

    def _missing(self, now: float, alert_exists: bool) -> bool:
        if alert_exists:
            return True
        try:
            active.record(registry.DISKS_REPORT_ALERT, active.ActiveAlert(
                "Disks cannot read a valid size report on natedev.", now,
                "Open the Disks repair steps", "The Disks size report is missing on natedev.",
                "Alerts", registry.DISKS_REPORT_CLEARS,
            ))
        except OSError as error:
            print(f"disks record alert: {error}", file=sys.stderr)
        return True
