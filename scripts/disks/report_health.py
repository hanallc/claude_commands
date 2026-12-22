"""Track a missing size report and keep one alert active until it recovers."""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from subprocess import TimeoutExpired, run
from threading import Lock
from time import time
from typing import Literal

from scripts.alerts import active, registry
from scripts.disks import measure
from scripts.lib import conf

# systemd uses /run/<name> for RuntimeDirectory and /var/lib/<name> for StateDirectory.
STATE_ROOT = Path("/var/lib")


def _not_on_yet(report_path: Path) -> bool:
    name = report_path.parent.name
    if not name or name == ".." or name.startswith("-"):
        return False
    try:
        _ = (STATE_ROOT / name / "service-turned-on").lstat()
    except FileNotFoundError:
        try:
            result = run(
                ["systemctl", "show", "-p", "LoadState", "--value", f"{name}.service"],
                capture_output=True, timeout=2,
            )
        except (OSError, TimeoutExpired):
            return False
        return result.returncode == 0 and result.stdout in (b"not-found", b"not-found\n")
    except OSError:
        return False
    return False


@dataclass(frozen=True)
class UnavailableSizeReport:
    status: Literal[404, 503]
    reason: str
    state: Literal["no_setting", "not_on_yet", "fault"]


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
            path = settings.value("tonnage_file", str, default=None, allow_blank=True)
            if path is None:
                if outage is not None:
                    self._clear()
                return UnavailableSizeReport(404, "This host has no size report setting.", "no_setting")
            try:
                report = self._samples.read(settings, updated_since=int(outage.since) if outage is not None else 0)
            except FileNotFoundError:
                if _not_on_yet(Path(os.path.expanduser(path))):
                    if outage is not None:
                        self._clear()
                    return UnavailableSizeReport(404, "Folder sizes are not on yet.", "not_on_yet")
                self._missing(now, outage is not None)
                return UnavailableSizeReport(404, "The size report is not available.", "fault")
            except measure.StaleSizeReport as error:
                return UnavailableSizeReport(503, str(error), "fault")
            except (OSError, ValueError) as error:
                print(f"disks size report: {error}", file=sys.stderr)
                self._missing(now, outage is not None)
                return UnavailableSizeReport(503, "The size report could not be read.", "fault")
            if outage is not None:
                self._clear()
            return report

    def _clear(self) -> None:
        try:
            active.clear(registry.DISKS_REPORT_ALERT)
        except OSError as error:
            print(f"disks clear alert: {error}", file=sys.stderr)

    def _missing(self, now: float, alert_exists: bool) -> None:
        if alert_exists:
            return
        host = conf.local_host_key_name()
        try:
            active.record(registry.DISKS_REPORT_ALERT, active.ActiveAlert(
                f"Disks cannot read a valid size report on {host}.", now,
                "Open the Disks repair steps", f"The Disks size report is missing on {host}.",
                "Alerts", registry.DISKS_REPORT_CLEARS,
            ))
        except OSError as error:
            print(f"disks record alert: {error}", file=sys.stderr)
