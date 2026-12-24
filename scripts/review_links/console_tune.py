"""Publish settings from the console."""

if __name__ == "__main__":
    try:
        with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as package_root:
            exec(package_root.read(), {"__file__": package_root.name})
    except FileNotFoundError:
        pass

import argparse
from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import IntEnum
from fractions import Fraction
from itertools import batched
import os
from pathlib import Path
import platform
import re
import subprocess
import sys

from scripts.build_queue import limits_view
from scripts.build_targets import target_config
from scripts.lib import conf, live_settings, main_publish, ssh_command, tune
from scripts.whoami import github_unlock

PAGE_PATH = "/console/tune"
DECIMAL_VALUE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)")
TUNE = (str(Path(__file__).resolve().parents[1] / "lib/py"),
        str(Path(__file__).resolve().parents[1] / "lib/tune.py"))
CONSOLE_TUNE = (TUNE[0], str(Path(__file__).resolve()))
CREDIT_USE = CONSOLE_TUNE
MACHINE_SETTINGS = "--machine-settings"
CHANGED_LIMIT = "The limit changed. Check the current value and try again."


class BuildSaveExit(IntEnum):
    """Exit codes for the Save command of the Machines page."""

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
MACHINES_PAGE = "machines"

SETTINGS: dict[tuple[str, str], TunableSetting] = {
    (SETTINGS_PAGE, github_unlock.UNLOCK_DAYS_KEY): TunableSetting("accounts", "Settings", Decimal(1), Decimal(90), Decimal(1)),
}


@dataclass(frozen=True)
class TuneOutcome:
    """The tune result and the live setting read after the attempt."""

    result: Saved | Refused | SaveConflict | SaveFailed
    live: conf.UsableLiveValue[str] | conf.UnavailableValue
    live_read_at: float | None = None
    # The value that the next save of a Machines control must send.
    setting_value: str | None = None


def save(page: str, key: str, value: str) -> TuneOutcome:
    """Check the registered setting, publish it, and read its live value."""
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


def editable_lanes(config: conf.ConfigRead) -> dict[str, str]:
    lanes = limits_view.lane_settings(config)
    entries = config.settings
    if isinstance(entries, dict):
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


def build_setting_value(config: conf.ConfigRead, key: str) -> str | None:
    """Return the live value of a setting the page can save."""
    if key.startswith("enabled."):
        target = key.removeprefix("enabled.")
        targets = (*target_config.machine_names(config), *(use.partition(".")[0] for use in aws_uses(config)))
        switch = limits_view.target_switches(config, targets).get(target)
        return switch.value if switch is not None and switch.editable else None
    return editable_lanes(config).get(key)


def publish_machine_setting(document: str, key: str, value: str, words: str) -> Saved | Refused | SaveFailed:
    """Check the live range before submitting a machine change to the journal."""
    try:
        conf.check(document, key, value)
    except ValueError as error:
        return Refused(str(error))
    return publish_setting(document, key, value, why="The user changed this setting on Machines.",
                           user_words=f"{words} on the Machines page")


@dataclass(frozen=True)
class SettingChange:
    """One key that a save must write, with the value that the user saw."""

    key: str
    old: str
    new: str

    def words(self) -> str:
        group, _, name = self.key.partition(".")
        match group:
            case "enabled":
                return f"Switch {name} {self.new}"
            case "lanes":
                return f"Set the {name} lane limit to {self.new}"
            case "cap":
                return f"Set {self.key} to {self.new} USD per hour"
            case _:
                return f"Set {self.key} to {self.new}"


def stored_spelling(key: str, value: str) -> str:
    """Check the form of a switch or a lane limit and give its stored spelling."""
    if key.startswith("enabled."):
        return limits_view.switch_value(value)
    return limits_view.editable_lane_count(value) if key.startswith("lanes.") else value


def same_value(key: str, left: str, right: str) -> bool:
    if key.startswith("cap."):
        return conf.decimal(left) == conf.decimal(right)
    return stored_spelling(key, left) == stored_spelling(key, right)


class SettingChanged(Exception):
    """The journal found a different value from the one the user saw."""


def stage_changes(document: str, changes: Sequence[SettingChange]) -> None:
    """Compare each displayed value at the journal, then save all changes in one step."""
    changes = [replace(change, new=stored_spelling(change.key, change.new)) for change in changes]
    by_key = {change.key: change for change in changes}

    def check_displayed(key: str, current: str) -> None:
        # The journal calls this for each key before it records a change, while it holds the lock.
        # A repeat after a stop finds the new value, because the journal restored it.
        change = by_key[key]
        if not (same_value(key, current, change.old) or same_value(key, current, change.new)):
            raise SettingChanged(CHANGED_LIMIT)

    def describe(row: live_settings.WaitingChange, current: str) -> str:
        change = by_key[row.key]
        return (f"{tune.SUBJECT}{document}): {change.key} {current} -> {change.new}\n\n"
                "The user changed this setting on Machines.\n\n"
                f"User-Approved: {change.words()} on the Machines page\n"
                f"Changed-By: {tune.ON_THE_CONSOLE}")

    saved = live_settings.stage_saves(
        document, [live_settings.WaitingChange(document, change.key, change.new, "") for change in changes],
        check=check_displayed, describe=describe)
    if isinstance(saved, live_settings.UnchangedSave):
        return
    _ = live_settings.start_readers(document)
    _ = live_settings.write_mac_values(document, {key: by_key[key].new for key in saved.replaced_values}, order=saved.order)


def publish_changes(document: str, changes: Sequence[SettingChange]) -> Saved | SaveConflict | SaveFailed:
    """Save all changes of one control of the Machines page in one step."""
    command = (*CONSOLE_TUNE, MACHINE_SETTINGS, "--", document,
               *(word for change in changes for word in (change.key, change.old, change.new)))
    try:
        done = subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as error:
        return SaveFailed(" ".join(str(error).split()))
    return SaveConflict(CHANGED_LIMIT) if done.returncode == BuildSaveExit.CONFLICT else _publish_result(done)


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
    if argv[:1] == [MACHINE_SETTINGS]:
        return machine_settings_main(argv)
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


def machine_settings_main(argv: list[str]) -> int:
    """Save the changes of one control on the machine that owns the journal."""
    parser = argparse.ArgumentParser(description=machine_settings_main.__doc__)
    _ = parser.add_argument(MACHINE_SETTINGS, action="store_true", required=True)
    _ = parser.add_argument("document")
    _ = parser.add_argument("rows", nargs="+", metavar="key old new")
    try:
        args = parser.parse_args(argv, namespace=MachineSettingsArguments())
        changes = [SettingChange(*row) for row in batched(args.rows, 3, strict=True)]
        config = conf.read(args.document)
        for change in changes:
            if change.key.startswith(("lanes.", "enabled.")) and build_setting_value(config, change.key) is None:
                raise conf.Unusable("The live limit is unavailable or this page cannot change it.")
        if platform.system() == "Darwin":
            return ssh_command.forward("review_links/console_tune.py", argv, label="tune",
                                       ssh_program=os.environ.get("ZONE_SSH") or "ssh")
        stage_changes(args.document, changes)
        return BuildSaveExit.SAVED
    except SettingChanged as conflict:
        print(conflict, file=sys.stderr)
        return BuildSaveExit.CONFLICT
    except SystemExit as error:
        return error.code if isinstance(error.code, int) else BuildSaveExit.REFUSED
    except (conf.InvalidKey, ValueError, main_publish.Refusal, OSError) as error:
        print(f"tune: {error}", file=sys.stderr)
        return BuildSaveExit.REFUSED


class MachineSettingsArguments(argparse.Namespace):
    document: str = ""
    rows: list[str] = []


if __name__ == "__main__":
    raise SystemExit(main())
