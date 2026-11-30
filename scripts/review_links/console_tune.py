"""Publish settings from console pages."""

if __name__ == "__main__":
    try:
        with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as package_root:
            exec(package_root.read(), {"__file__": package_root.name})
    except FileNotFoundError:
        pass

import argparse
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
from threading import Lock
import time
from typing import Literal

from scripts.build_queue import limits_view
from scripts.lib import conf, live_settings, user_zone, waiting_rows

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


BUILDS_PAGE = "builds"
NO_LIMIT = "No limit"
SETTINGS: dict[tuple[str, str], TunableSetting | str] = {
    (BUILDS_PAGE, waiting_rows.RUN_LIMIT_PREFIX + "*"): waiting_rows.RUN_LIMIT_STEM,
    (BUILDS_PAGE, "gpu_test_slots"): "build_admission",
    (BUILDS_PAGE, "cloud_gate_slots"): "build_admission",
    (BUILDS_PAGE, "daily_limit_usd"): "aws_target",
    (BUILDS_PAGE, "max_steps"): "hana_aws",
}
BUILD_SAVE_LOCK = Lock()


@dataclass(frozen=True)
class BuildSetting:
    document: str
    source: Path
    key: str
    rule: str
    current: str | None
    whole: bool
    minimum: str | None
    maximum: str | None
    removable: bool

    def validate(self, value: str) -> Decimal:
        config = conf.ConfigRead(self.document, self.source, {self.key: conf.Setting(value, self.rule, 0)},
                                 repository_allowed=False)
        return config.value(self.key, conf.decimal, recover_invalid=False)

    def browser_fields(self) -> dict[str, object]:
        return {"current": self.current, "whole": self.whole, "removable": self.removable,
                "minimum": self.minimum, "maximum": self.maximum}


def build_setting(key: str) -> BuildSetting | Refused:
    family = waiting_rows.RUN_LIMIT_PREFIX + "*"
    repository_limit = waiting_rows.run_limit_key(waiting_rows.RUN_LIMIT_STEM, key)
    document = SETTINGS.get((BUILDS_PAGE, family if repository_limit else key))
    if not isinstance(document, str) or key == family:
        return Refused("This page cannot change that setting.")
    source = conf.path(document)
    try:
        text = live_settings.source_text(document)
    except (OSError, UnicodeError):
        return Refused("The setting is not available.")
    entries = conf.settings(text)
    if conf.host_override(source, entries, key) is not None:
        return Refused("This page cannot change that setting.")
    entry = entries.get(key)
    template = ""
    if repository_limit:
        if not limits_view.known_repository(key.removeprefix(waiting_rows.RUN_LIMIT_PREFIX)):
            return Refused("The repository is not known.")
        lines = text.splitlines()
        template = waiting_rows.run_limit_template(lines, waiting_rows.run_limit_mark(lines))
    if entry is None and not template:
        return Refused("This page cannot change that setting.")
    rule = entry.limit if entry is not None else template
    form, colon, bounds = rule.partition(":")
    if colon and form in ("# whole", "# range"):
        try:
            low, high = (part.strip() for part in bounds.split(".."))
            minimum = format(conf.decimal(low), "f") if low else None
            maximum = format(conf.decimal(high), "f") if high else None
            current = format(conf.decimal(entry.value), "f") if entry is not None else None
            setting = BuildSetting(document, source, key, rule, current, form == "# whole",
                                   minimum, maximum, bool(template))
            _ = setting.validate(entry.value if entry is not None else low or high or "0")
            return setting
        except ValueError:
            pass
    return Refused("The setting bounds are not available.")


@dataclass(frozen=True)
class MissingLiveKey:
    """The live configuration has no entry for a removable key."""


@dataclass(frozen=True)
class TuneOutcome:
    """The tune result and the live setting read after the attempt."""

    result: Saved | Refused | SaveFailed
    live: conf.UsableLiveValue[str] | conf.UnavailableValue | MissingLiveKey
    live_read_at: float | None = None


def save(page: str, key: str, value: str | None) -> TuneOutcome:
    """Check the registered setting, publish it, and read its live value."""
    if page == BUILDS_PAGE:
        with BUILD_SAVE_LOCK:
            return save_build_limit(key, value)
    if value is None or not isinstance(setting := SETTINGS.get((page, key)), TunableSetting):
        reason = "This page cannot change that setting."
        return TuneOutcome(Refused(reason), conf.UnavailableValue(reason))
    checked = setting.validate(value)
    result: Saved | Refused | SaveFailed = checked if isinstance(checked, Refused) else publish_setting(
        setting.document, key, format(checked, "f"),
        why=f"The user confirmed the change with Go on the {setting.page_title} page.",
        user_words=f"{key} set to {checked:f} with Go on the {setting.page_title} page")
    return TuneOutcome(result, live_value(setting.document, key))


def save_build_limit(key: str, value: str | None) -> TuneOutcome:
    setting = build_setting(key)
    if isinstance(setting, Refused):
        return TuneOutcome(setting, conf.UnavailableValue(setting.reason))
    old = setting.current if setting.current is not None else NO_LIMIT
    try:
        if value is None and not setting.removable:
            raise ValueError("This page cannot remove that setting.")
        number = None if value is None else format(setting.validate(_live_decimal(value)), "f")
        if number is not None:
            _ = live_settings.editable_setting(setting.document, key, number)
        local_time = datetime.now(user_zone.user_zone()).strftime("%H:%M %Z")
    except (OSError, ValueError) as error:
        live = conf.UnavailableValue(str(error)) if setting.current is None else conf.UsableLiveValue(setting.current)
        return TuneOutcome(Refused(str(error)), live)
    new = number if number is not None else NO_LIMIT
    result = publish_setting(setting.document, key, number,
        why=f"nate changed {key} with Save on the Builds page.",
        user_words=f"Save on the Builds page, {local_time}, {key} {old} to {new}")
    read_at = time.time()
    return TuneOutcome(result, live_build_limit(setting), read_at)


def live_build_limit(setting: BuildSetting) -> conf.UsableLiveValue[str] | conf.UnavailableValue | MissingLiveKey:
    reading = conf.read(setting.document)
    if (setting.removable and isinstance(reading.settings, dict)
            and reading.effective_key(setting.key) not in reading.settings):
        return MissingLiveKey()
    return usable_live_value(reading.origin(setting.key, _build_decimal))


def live_value(document: str, key: str) -> conf.UsableLiveValue[str] | conf.UnavailableValue:
    return usable_live_value(conf.read(document).origin(key, _live_decimal))


def usable_live_value(live: conf.UsableLiveValue[str] | conf.RecoveredValue[str] | conf.UnavailableValue
                      ) -> conf.UsableLiveValue[str] | conf.UnavailableValue:
    if isinstance(live, conf.RecoveredValue):
        return conf.UnavailableValue(live.reason)
    return live


def _live_decimal(value: str) -> str:
    if len(value) > 64 or not DECIMAL_VALUE.fullmatch(value):
        raise ValueError("The live setting is not a decimal number.")
    return value


def _build_decimal(value: str) -> str:
    return format(conf.decimal(value), "f")


def publish_setting(file: str, key: str, value: str | None, *, why: str, user_words: str) -> Saved | SaveFailed:
    """Run tune, or tune --remove for no value, and report its last error line if it fails."""
    return _publish((*TUNE, file, key, "--remove" if value is None else value), why=why, user_words=user_words)


def publish_credit_use(label: str, value: str, *, why: str, user_words: str) -> Saved | SaveFailed:
    """Send a credit switch to the shared settings Save."""
    return _publish((*CREDIT_USE, label, value), why=why, user_words=user_words)


def run(command: tuple[str, ...], *, capture_output: bool, text: Literal[True],
        check: bool) -> subprocess.CompletedProcess[str]:
    """Run one tune command; a test replaces this name to keep its other commands real."""
    return subprocess.run(command, capture_output=capture_output, text=text, check=check)


def _publish(command: tuple[str, ...], *, why: str, user_words: str) -> Saved | SaveFailed:
    try:
        done = run((*command, "--why", why, "--user-words", user_words), capture_output=True, text=True, check=False)
    except OSError as error:
        return SaveFailed(" ".join(str(error).split()))
    if done.returncode:
        lines = done.stderr.strip().splitlines()
        return SaveFailed(" ".join(lines[-1].split()) if lines else f"Tune exited {done.returncode}.")
    return Saved()


def main(arguments: list[str] | None = None) -> int:
    """Publish one account's credit switch through tune."""
    from scripts.build_hold.override_guard import refuse_overrides
    from scripts.lib import main_publish, tune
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
