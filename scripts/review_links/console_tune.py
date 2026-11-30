"""Publish settings from the console."""

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
import re
import subprocess

from scripts.lib import conf

PAGE_PATH = "/console/tune"
DECIMAL_VALUE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)")
TUNE = (str(Path(__file__).resolve().parents[1] / "lib/py"),
        str(Path(__file__).resolve().parents[1] / "lib/tune.py"))


@dataclass(frozen=True)
class Saved:
    """The page change is saved."""


@dataclass(frozen=True)
class Refused:
    """The page rejected the request."""

    reason: str


@dataclass(frozen=True)
class SaveFailed:
    """The save attempt failed."""

    reason: str


@dataclass(frozen=True)
class TunableSetting:
    """One setting that a page can publish within a range and step."""

    document: str
    page_title: str
    minimum: Decimal
    maximum: Decimal
    step: Decimal

    def validate(self, value: str) -> Decimal | Refused:
        if len(value) > 64 or not DECIMAL_VALUE.fullmatch(value):
            return Refused("Enter a decimal number.")
        number = Decimal(value)
        if not self.minimum <= number <= self.maximum:
            return Refused(f"Enter a value from {self.minimum} to {self.maximum}.")
        if (Fraction(number) - Fraction(self.minimum)) % Fraction(self.step):
            return Refused(f"Use steps of {self.step} from {self.minimum}.")
        return number


SETTINGS: dict[tuple[str, str], TunableSetting] = {}


@dataclass(frozen=True)
class TuneOutcome:
    """The tune result and the live setting read after the attempt."""

    result: Saved | Refused | SaveFailed
    live: conf.UsableLiveValue[str] | conf.UnavailableValue


def save(page: str, key: str, value: str) -> TuneOutcome:
    """Check the registered setting, publish it, and read its live value."""
    if (setting := SETTINGS.get((page, key))) is None:
        reason = "This page cannot change that setting."
        return TuneOutcome(Refused(reason), conf.UnavailableValue(reason))
    checked = setting.validate(value)
    result: Saved | Refused | SaveFailed = checked if isinstance(checked, Refused) else publish_setting(
        setting.document, key, format(checked, "f"),
        why=f"The user confirmed the change with Go on the {setting.page_title} page.",
        user_words=f"{key} set to {checked:f} with Go on the {setting.page_title} page")
    live = conf.read(setting.document).origin(key, _live_decimal)
    if isinstance(live, conf.RecoveredValue):
        live = conf.UnavailableValue(live.reason)
    return TuneOutcome(result, live)


def _live_decimal(value: str) -> str:
    if len(value) > 64 or not DECIMAL_VALUE.fullmatch(value):
        raise ValueError("The live setting is not a decimal number.")
    return value


def publish_setting(file: str, key: str, value: str, *, why: str, user_words: str,
                    arguments: tuple[str, ...] = ()) -> Saved | SaveFailed:
    """Run tune and report its last error line if it fails."""
    try:
        done = subprocess.run((*TUNE, file, key, value, "--why", why, "--user-words", user_words, *arguments),
                              capture_output=True, text=True, check=False)
    except OSError as error:
        return SaveFailed(" ".join(str(error).split()))
    if done.returncode:
        lines = done.stderr.strip().splitlines()
        return SaveFailed(" ".join(lines[-1].split()) if lines else f"Tune exited {done.returncode}.")
    return Saved()
