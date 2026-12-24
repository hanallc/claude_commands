"""Publish settings from the console."""

if __name__ == "__main__":
    try:
        with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as package_root:
            exec(package_root.read(), {"__file__": package_root.name})
    except FileNotFoundError:
        pass

import argparse
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import IntEnum, StrEnum
from fractions import Fraction
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import time

from scripts.build_queue import limits_view
from scripts.build_targets import target_config
from scripts.lib import conf, live_settings, main_publish, ssh_command, tune, user_zone
from scripts.whoami import github_unlock

PAGE_PATH = "/console/tune"
DECIMAL_VALUE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)")
TUNE = (str(Path(__file__).resolve().parents[1] / "lib/py"),
        str(Path(__file__).resolve().parents[1] / "lib/tune.py"))
CONSOLE_TUNE = (TUNE[0], str(Path(__file__).resolve()))
CREDIT_USE = CONSOLE_TUNE
CHANGED_LIMIT = "The limit changed. Check the current value and try again."


class BuildSaveExit(IntEnum):
    """Exit codes for the Builds Save command."""

    SAVED = 0
    REFUSED = 2
    CONFLICT = 3


@dataclass(frozen=True)
class Saved:
    """The page change is saved."""


@dataclass(frozen=True)
class Refused:
    """The page rejected the request."""

    reason: str


@dataclass(frozen=True)
class SaveConflict:
    """The user saw an older value."""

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
BUILDS_PAGE = "builds"
MACHINES_PAGE = "machines"


class LanePage(StrEnum):
    BUILDS = BUILDS_PAGE
    MACHINES = MACHINES_PAGE


SETTINGS: dict[tuple[str, str], TunableSetting] = {
    (SETTINGS_PAGE, github_unlock.UNLOCK_DAYS_KEY): TunableSetting("accounts", "Settings", Decimal(1), Decimal(90), Decimal(1)),
}


@dataclass(frozen=True)
class TuneOutcome:
    """The tune result and the live setting read after the attempt."""

    result: Saved | Refused | SaveConflict | SaveFailed
    live: conf.UsableLiveValue[str] | conf.UnavailableValue
    live_read_at: float | None = None


def save(page: str, key: str, value: str, *, shown_value: str = "") -> TuneOutcome:
    """Check the registered setting, publish it, and read its live value."""
    if page == BUILDS_PAGE or (page == MACHINES_PAGE and key.startswith(("lanes.", "enabled."))):
        return save_lane(LanePage(page), key, value, shown_value)
    if (setting := SETTINGS.get((page, key))) is None:
        reason = "This page cannot change that setting."
        return TuneOutcome(Refused(reason), conf.UnavailableValue(reason))
    checked = setting.validate(value)
    result = checked if isinstance(checked, Refused) else publish_setting(
        setting.document, key, format(checked, "f"),
        why=f"The user confirmed the change with Go on the {setting.page_title} page.",
        user_words=f"{key} set to {checked:f} with Go on the {setting.page_title} page")
    live = conf.read(setting.document).origin(key, _live_decimal)
    if isinstance(live, conf.RecoveredValue):
        live = conf.UnavailableValue(live.reason)
    return TuneOutcome(result, live)


def save_lane(page: LanePage, key: str, value: str, shown_value: str) -> TuneOutcome:
    """Validate the form and report the result of the journal Save."""
    document = limits_view.LANE_SETTINGS_DOCUMENT
    read_at = time.time()
    current_value = build_setting_value(conf.read(document), key, page)
    if current_value is None:
        reason = "The live limit is unavailable or this page cannot change it."
        return TuneOutcome(Refused(reason), conf.UnavailableValue(reason))
    live = conf.UsableLiveValue(current_value)
    convert = build_value_reader(key)
    try:
        _ = convert(shown_value)
    except ValueError:
        return TuneOutcome(Refused(f"Send the limit shown on the {page.title()} page."), live, read_at)
    try:
        value = convert(value)
        _ = live_settings.editable_setting(document, key, value)
        local_time = datetime.now(user_zone.user_zone()).strftime("%H:%M %Z")
    except (OSError, ValueError) as error:
        return TuneOutcome(Refused(str(error)), live, read_at)
    result = (publish_build_limit(key, value, shown_value, local_time) if page is LanePage.BUILDS
              else publish_build_limit(key, value, shown_value, local_time, page=page))
    if isinstance(result, BuildLimitChanged):
        return TuneOutcome(SaveConflict(CHANGED_LIMIT), conf.UsableLiveValue(result.value), result.read_at)
    read_at = time.time()
    current = conf.read(document).origin(key, convert)
    if isinstance(current, conf.RecoveredValue):
        current = conf.UnavailableValue(current.reason)
    return TuneOutcome(result, current, read_at)


def editable_lanes(config: conf.ConfigRead, page: LanePage) -> dict[str, str]:
    lanes = {setting.key: setting.value for rows in limits_view.lane_settings(config, include_off=page is LanePage.MACHINES).values()
             for setting in rows.values()}
    entries = config.settings
    if page is LanePage.MACHINES and isinstance(entries, dict):
        for usage in aws_uses(config):
            key = f"lanes.{usage}"
            if key in entries and conf.host_override(entries, key) is None:
                live = config.origin(key, limits_view.editable_lane_count)
                if isinstance(live, conf.UsableLiveValue):
                    lanes[key] = live.value
    return lanes


def aws_uses(config: conf.ConfigRead) -> tuple[str, ...]:
    """Include AWS uses even when the target is off or only available by name."""
    entries = config.values()
    return tuple(key.removeprefix("cap.") for key in entries
                 if key.startswith("cap.") and "lanes." + key[4:] in entries)


def build_setting_value(config: conf.ConfigRead, key: str, page: LanePage = LanePage.BUILDS) -> str | None:
    """Return the live value of a setting the page can save."""
    if key.startswith("enabled."):
        target = key.removeprefix("enabled.")
        targets = limits_view.LANE_TARGETS
        if page is LanePage.MACHINES:
            targets = (*target_config.machine_names(config),
                       *(use.partition(".")[0] for use in aws_uses(config)))
        switch = limits_view.target_switches(config, targets).get(target)
        return switch.value if switch is not None and switch.editable else None
    return editable_lanes(config, page).get(key)


def publish_machine_setting(document: str, key: str, value: str, words: str) -> Saved | Refused | SaveFailed:
    """Check the live range before submitting a machine change to the journal."""
    try:
        conf.check(document, key, value)
    except ValueError as error:
        return Refused(str(error))
    return publish_setting(document, key, value, why="The user changed this setting on Machines.",
                           user_words=f"{words} on the Machines page")


def build_value_reader(key: str) -> Callable[[str], str]:
    return limits_view.switch_value if key.startswith("enabled.") else limits_view.editable_lane_count


class BuildLimitChanged(Exception):
    """The journal found a different limit from the one the user saw."""

    def __init__(self, value: str, read_at: float) -> None:
        super().__init__(CHANGED_LIMIT)
        self.value: str = value
        self.read_at: float = read_at


def stage_build_limit(key: str, value: str, shown_value: str, local_time: str, *,
                      page: LanePage = LanePage.BUILDS) -> None:
    """Compare the displayed value at the journal and publish the accepted change."""
    document = limits_view.LANE_SETTINGS_DOCUMENT
    convert = build_value_reader(key)

    value = convert(value)

    def check_displayed(current: str) -> None:
        observed, displayed = convert(current), convert(shown_value)
        if (observed != displayed if key.startswith("enabled.") else int(observed) != int(displayed)):
            raise BuildLimitChanged(current, time.time())

    def describe(current: str) -> str:
        # The journal calls this before it records a change, while it holds the lock.
        check_displayed(current)
        if page is LanePage.MACHINES:
            action = (f"Switch {key.removeprefix('enabled.')} {value}" if key.startswith("enabled.")
                      else f"Set the {key.removeprefix('lanes.')} lane limit to {value}")
            return (f"{tune.SUBJECT}{document}): {key} {current} -> {value}\n\n"
                    "The user changed this setting on Machines.\n\n"
                    f"User-Approved: {action} on the Machines page\n"
                    f"Changed-By: {tune.ON_THE_CONSOLE}")
        return (f"{tune.SUBJECT}{document}): {key} {current} -> {value}\n\n"
                f"The user changed {key} on the Builds page.\n\n"
                f"User-Approved: Save on the Builds page, {local_time}, {key} {current} to {value}\n"
                f"Changed-By: {tune.ON_THE_CONSOLE}")

    saved = live_settings.stage_save(live_settings.WaitingChange(document, key, value, ""), describe=describe)
    if isinstance(saved, live_settings.UnchangedSave):
        # The journal confirmed that the requested value was already live.
        check_displayed(value)
        return
    _ = live_settings.start_readers(document)
    _ = live_settings.write_mac(document, key, value, order=saved.order)


def publish_build_limit(key: str, value: str, shown_value: str,
                        local_time: str, *, page: LanePage = LanePage.BUILDS) -> Saved | SaveFailed | BuildLimitChanged:
    source = ("--lane-page", page) if page is LanePage.MACHINES else ()
    command = (*CONSOLE_TUNE, "--build-limit", *source, "--", key, value, shown_value, local_time)
    try:
        done = subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as error:
        return SaveFailed(" ".join(str(error).split()))
    if done.returncode == BuildSaveExit.CONFLICT:
        observed = done.stdout.split()
        if len(observed) == 2:
            try:
                value = build_value_reader(key)(observed[0])
                read_at = float(observed[1])
            except ValueError:
                return SaveFailed("The journal did not report the current limit and read time.")
            return BuildLimitChanged(value, read_at)
    return _publish_result(done)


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
        done = subprocess.run((*command, "--why", why, "--user-words", user_words, "--changed-by", tune.ON_THE_CONSOLE),
                              capture_output=True, text=True, check=False)
    except OSError as error:
        return SaveFailed(" ".join(str(error).split()))
    return _publish_result(done)


def _publish_result(done: subprocess.CompletedProcess[str]) -> Saved | SaveFailed:
    if done.returncode:
        lines = done.stderr.strip().splitlines()
        return SaveFailed(" ".join(lines[-1].split()) if lines else f"Tune exited {done.returncode}.")
    return Saved()


def main(arguments: list[str] | None = None) -> int:
    """Publish a console Save through the settings journal."""
    from scripts.build_hold.override_guard import refuse_overrides
    from scripts.whoami.note_file import InvalidAccountLabel

    refuse_overrides(Path(__file__), "review_links/console_tune.py")
    argv = sys.argv[1:] if arguments is None else arguments
    if argv[:1] == ["--build-limit"]:
        return build_limit_main(argv)
    parser = argparse.ArgumentParser(description=main.__doc__)
    _ = parser.add_argument("credit_use_for", metavar="account")
    _ = parser.add_argument("value", choices=("on", "off"))
    _ = parser.add_argument("--why", required=True)
    _ = parser.add_argument("--user-words", required=True)
    tune.add_changed_by(parser)
    try:
        args = parser.parse_args(argv, namespace=tune.RequestedValueChange())
        account = live_settings.credit_use_account(args.credit_use_for or "")
        if isinstance(account, InvalidAccountLabel):
            raise conf.Unusable("Use a codexN label or a claudeN label for credit use.")
        args.file, args.key = live_settings.CREDIT_USE_STEM, live_settings.credit_use_key(account.tool)
        argv = tune.with_changed_by(args, argv)
        for name, value in (("--why", args.why), ("--user-words", args.user_words), ("--changed-by", args.changed_by)):
            if not value.strip() or "\n" in value or "\r" in value:
                raise conf.Unusable(f"{name} must be one nonempty line")
        if platform.system() == "Darwin":
            return ssh_command.forward("review_links/console_tune.py", argv, label="tune",
                                       ssh_program=os.environ.get("ZONE_SSH") or "ssh")
        return tune.change(args)
    except SystemExit as error:
        return error.code if isinstance(error.code, int) else 2
    except (conf.InvalidKey, conf.Unusable, main_publish.Refusal, OSError, UnicodeError) as error:
        print(f"tune: {error}", file=sys.stderr)
        return 2


def build_limit_main(argv: list[str]) -> int:
    """Publish a lane limit on the machine that owns the journal."""
    parser = argparse.ArgumentParser(description=build_limit_main.__doc__)
    _ = parser.add_argument("--build-limit", action="store_true", required=True)
    _ = parser.add_argument("--lane-page", type=LanePage, choices=tuple(LanePage), default=LanePage.BUILDS)
    _ = parser.add_argument("key")
    _ = parser.add_argument("value")
    _ = parser.add_argument("shown_value")
    _ = parser.add_argument("local_time")
    try:
        args = parser.parse_args(argv, namespace=BuildLimitArguments())
        if build_setting_value(conf.read(limits_view.LANE_SETTINGS_DOCUMENT), args.key, args.lane_page) is None:
            raise conf.Unusable("The live limit is unavailable or this page cannot change it.")
        convert = build_value_reader(args.key)
        for value in (args.value, args.shown_value):
            _ = convert(value)
        if not args.local_time.strip() or len(args.local_time.splitlines()) != 1:
            raise conf.Unusable("The local time must fit on one line.")
        if platform.system() == "Darwin":
            return ssh_command.forward("review_links/console_tune.py", argv, label="tune",
                                       ssh_program=os.environ.get("ZONE_SSH") or "ssh")
        stage_build_limit(args.key, args.value, args.shown_value, args.local_time, page=args.lane_page)
        return BuildSaveExit.SAVED
    except BuildLimitChanged as conflict:
        print(conflict.value, conflict.read_at)
        print(str(conflict), file=sys.stderr)
        return BuildSaveExit.CONFLICT
    except SystemExit as error:
        return error.code if isinstance(error.code, int) else BuildSaveExit.REFUSED
    except (conf.InvalidKey, ValueError, main_publish.Refusal, OSError) as error:
        print(f"tune: {error}", file=sys.stderr)
        return BuildSaveExit.REFUSED


class BuildLimitArguments(argparse.Namespace):
    lane_page: LanePage = LanePage.BUILDS
    key: str = ""
    value: str = ""
    shown_value: str = ""
    local_time: str = ""


if __name__ == "__main__":
    raise SystemExit(main())
