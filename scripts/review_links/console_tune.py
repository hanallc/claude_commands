"""Publish settings from the console."""

if __name__ == "__main__":
    try:
        with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as package_root:
            exec(package_root.read(), {"__file__": package_root.name})
    except FileNotFoundError:
        pass

import argparse
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
import os
from pathlib import Path
import platform
import re
import subprocess
import sys

from scripts.lib import conf
from scripts.whoami import github_unlock

PAGE_PATH = "/console/tune"
DECIMAL_VALUE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)")
TUNE = (str(Path(__file__).resolve().parents[1] / "lib/py"),
        str(Path(__file__).resolve().parents[1] / "lib/tune.py"))
CREDIT_USE = (TUNE[0], str(Path(__file__).resolve()))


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


SETTINGS_PAGE = "settings"
SETTINGS: dict[tuple[str, str], TunableSetting] = {
    (SETTINGS_PAGE, github_unlock.UNLOCK_DAYS_KEY): TunableSetting("accounts", "Settings", Decimal(1), Decimal(90), Decimal(1)),
}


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


def publish_setting(file: str, key: str, value: str, *, why: str, user_words: str) -> Saved | SaveFailed:
    """Run tune and report its last error line if it fails."""
    return _publish((*TUNE, file, key, value), why=why, user_words=user_words)


def publish_credit_use(label: str, value: str, *, why: str, user_words: str) -> Saved | SaveFailed:
    """Send a credit switch to the shared settings Save."""
    return _publish((*CREDIT_USE, label, value), why=why, user_words=user_words)


def _publish(command: tuple[str, ...], *, why: str, user_words: str) -> Saved | SaveFailed:
    try:
        done = subprocess.run((*command, "--why", why, "--user-words", user_words),
                              capture_output=True, text=True, check=False)
    except OSError as error:
        return SaveFailed(" ".join(str(error).split()))
    if done.returncode:
        lines = done.stderr.strip().splitlines()
        return SaveFailed(" ".join(lines[-1].split()) if lines else f"Tune exited {done.returncode}.")
    return Saved()


def main(arguments: list[str] | None = None) -> int:
    """Publish one account's credit switch through tune."""
    from scripts.build_hold.override_guard import refuse_overrides
    from scripts.lib import live_settings, main_publish, tune
    from scripts.whoami.note_file import InvalidAccountLabel

    refuse_overrides(Path(__file__), "review_links/console_tune.py")
    argv = sys.argv[1:] if arguments is None else arguments
    parser = argparse.ArgumentParser(description=main.__doc__)
    _ = parser.add_argument("credit_use_for", metavar="account")
    _ = parser.add_argument("value", choices=("on", "off"))
    _ = parser.add_argument("--why", required=True)
    _ = parser.add_argument("--user-words", required=True)
    try:
        args = parser.parse_args(argv, namespace=tune.RequestedValueChange())
        account = live_settings.credit_use_account(args.credit_use_for or "")
        if isinstance(account, InvalidAccountLabel):
            raise conf.Unusable("Use a codexN label or a claudeN label for credit use.")
        args.file, args.key = live_settings.CREDIT_USE_STEM, live_settings.credit_use_key(account.tool)
        for name, value in (("--why", args.why), ("--user-words", args.user_words)):
            if not value.strip() or "\n" in value or "\r" in value:
                raise conf.Unusable(f"{name} must be one nonempty line")
        if platform.system() == "Darwin":
            return main_publish.forward("review_links/console_tune.py", argv, label="tune",
                                        ssh_program=os.environ.get("ZONE_SSH") or "ssh")
        return tune.change(args)
    except SystemExit as error:
        return error.code if isinstance(error.code, int) else 2
    except (conf.InvalidKey, conf.Unusable, main_publish.Refusal, OSError, UnicodeError) as error:
        print(f"tune: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
