"""Every alert we send: one row per alert, in its page section, with each threshold read live from config."""
from __future__ import annotations

import enum
from dataclasses import dataclass
from functools import cached_property

from scripts.lib import conf, machines


class Unit(enum.Enum):
    SECONDS = "seconds"
    MINUTES = "minutes"
    HOURS = "hours"
    DAYS = "days"
    GIB = "gib"
    MEGABYTES = "megabytes"
    PERCENT = "percent"
    RATIO = "ratio"
    USD = "usd"
    COUNT = "count"


@dataclass(frozen=True)
class Setting:
    """One config value, shown in its unit, with words before or after it."""
    file: str
    key: str
    unit: Unit
    before: str = ""
    after: str = ""


@dataclass(frozen=True, kw_only=True)
class _IntervalWithTickGrace(Setting):
    tick: Setting


@dataclass(frozen=True)
class Fixed:
    """A value that no config key holds; `source` names where it lives, if anywhere."""
    text: str
    source: str = ""


Part = Setting | Fixed


@dataclass(frozen=True)
class LinuxAlias:
    before: str = ""
    after: str = ""


@dataclass(frozen=True)
class ConfigText:
    file: str
    key: str


@dataclass(frozen=True)
class DutyRoute:
    """The existing setting that names the duty for this alert."""

    file: str
    key: str


class Switch(enum.Enum):
    ON = "On"
    LOCKED = "Locked"
    ALWAYS = "Always on"


@dataclass(frozen=True)
class Built:
    """The alert has a sender."""


@dataclass(frozen=True)
class Missing:
    """The alert has no working sender: the row is degraded and opens to these three lines."""
    wrong: str
    effect: str
    repair: str


BUILT = Built()
DISKS_REPORT_ALERT = 80
DISKS_REPORT_GRACE_KEY = "report.start_grace_seconds"
DISKS_REPORT_CLEARS = "A fresh, valid size report arrives."


@dataclass(frozen=True)
class Alert:
    number: int
    name: str
    starts: str | LinuxAlias
    threshold: tuple[Part, ...]
    goes_to: str | LinuxAlias | ConfigText | DutyRoute
    repeats: tuple[Part, ...]
    clears: str
    program: str
    sender: Built | Missing = BUILT
    switch: Switch = Switch.ON
    # Why a built alert has no switch; the page shows it as the tip of Locked.
    locked: str = ""


@dataclass(frozen=True)
class Section:
    title: str
    alerts: tuple[Alert, ...]


def _number(value: float) -> str:
    return f"{value:g}"


class Configs:
    """Read each config file once, so that one page render reads each file one time."""

    def __init__(self) -> None:
        self._files: dict[str, conf.ConfigRead | None] = {}

    def file(self, name: str) -> conf.ConfigRead | None:
        if name not in self._files:
            try:
                self._files[name] = conf.read(name)
            except (conf.Unusable, OSError, ValueError):
                self._files[name] = None
        return self._files[name]

    @cached_property
    def linux_alias(self) -> str:
        try:
            workstations = machines.workstations()
        except (conf.Unusable, OSError, ValueError):
            return "—"
        return next((entry.alias for entry in workstations if entry.platform == "linux"), "—")


def row_text(value: str | LinuxAlias | ConfigText, configs: Configs) -> str:
    if isinstance(value, LinuxAlias):
        return value.before + configs.linux_alias + value.after
    if isinstance(value, ConfigText):
        settings = configs.file(value.file)
        if settings is None:
            return "—"
        found = settings.origin(value.key, str)
        return "—" if isinstance(found, conf.UnavailableValue) else found.value
    return value


def shown_value(unit: Unit, value: float) -> str:
    match unit:
        case Unit.SECONDS:
            return shown_value(Unit.MINUTES, value / 60) if value % 60 == 0 else f"{_number(value)} s"
        case Unit.MINUTES:
            return f"{_number(value / 60)} h" if value >= 120 and value % 60 == 0 else f"{_number(value)} min"
        case Unit.HOURS:
            return f"{_number(value)} h"
        case Unit.GIB:
            return f"{_number(value)} GiB"
        case Unit.MEGABYTES:
            return f"{_number(value)} MB"
        case Unit.PERCENT:
            return f"{_number(value)} %"
        case Unit.RATIO:
            return f"{_number(round(value * 100, 2))} %"
        case Unit.USD:
            return f"${_number(value)}"
        case Unit.COUNT | Unit.DAYS:
            return _number(value)


def setting_text(part: Setting, configs: Configs) -> str:
    """The live value of one config key in its unit; an unreadable key shows as a dash.

    The read takes the value as the file holds it: the page shows a threshold and applies no limit of its own.
    """
    values = configs.file(part.file)
    if values is None:
        return "—"
    if part.unit is Unit.DAYS:
        found = values.origin(part.key, lambda text: " · ".join(text.split()), use_file_limits=False)
        shown = "" if isinstance(found, conf.UnavailableValue) else found.value + " days"
    else:
        number = values.origin(part.key, float, use_file_limits=False)
        shown = "" if isinstance(number, conf.UnavailableValue) else shown_value(part.unit, number.value)
    if not shown:
        return "—"
    if isinstance(part, _IntervalWithTickGrace):
        tick_config = configs.file(part.tick.file)
        if tick_config is None:
            return "—"
        tick = tick_config.origin(part.tick.key, float, use_file_limits=False)
        if isinstance(tick, conf.UnavailableValue):
            return "—"
        shown += f" + {shown_value(part.tick.unit, 2 * tick.value)}"
    return part.before + shown + part.after


def part_text(part: Part, configs: Configs) -> str:
    return setting_text(part, configs) if isinstance(part, Setting) else part.text


def parts_text(parts: tuple[Part, ...], configs: Configs) -> str:
    return " · ".join(part_text(part, configs) for part in parts) if parts else "—"


def part_source(part: Part) -> str:
    if isinstance(part, Fixed):
        return part.source
    source = f"{part.file}.conf {part.key}"
    if isinstance(part, _IntervalWithTickGrace):
        return f"{source} + 2 × {part_source(part.tick)}"
    return source


def parts_source(parts: tuple[Part, ...]) -> str:
    """The config keys behind the shown value, for its tip; empty when no key holds it."""
    return ", ".join(source for part in parts if (source := part_source(part)))


SWEEP = "scripts/lint/sweep.py"
GATE = "scripts/production/gate.py"
ADMISSION = "scripts/build_queue/admission_service.py"
MACHINE_WATCH = "scripts/buildlog/machine_watch.py"
HEAD_STALL = "scripts/build_queue/head_stall.py"
LEDGER = "scripts/aws_target/ledger.py"
STALL_WATCH = "scripts/production/stall_watch.py"
SEND = "scripts/message/send.py"
NONE: tuple[Part, ...] = ()


def _seconds(file: str, key: str, before: str = "") -> Setting:
    return Setting(file, key, Unit.SECONDS, before)


def _minutes(file: str, key: str) -> Setting:
    return Setting(file, key, Unit.MINUTES)


def _fixed(text: str, source: str = "") -> tuple[Part, ...]:
    return (Fixed(text, source),)


NIXOS_ALERT_NUMBERS = {
    "nixos.ups_battery": 6,
    "nixos.ups_power_back": 6,
    "nixos.ups_shutdown": 6,
    "nixos.ups_replace_battery": 6,
    "nixos.ups_no_contact": 6,
    "nixos.gpu_stopped": 7,
}
SECTIONS: tuple[Section, ...] = (
    Section("Machines and power", (
        Alert(1, "Machine down", "A machine does not answer, or runs no waiting step",
              (_seconds("build_targets", "excluded_notice_seconds"),
               _seconds("build_targets", "excluded_notice_seconds.mac", "Mac ")),
              "Phone · machine-outage-alerts duty", _fixed("Once per outage"), "Machine answers", MACHINE_WATCH),
        Alert(76, "Mac available with build queue turned off", "The Mac answers again while its switch is off",
              (_seconds("mac_test", "unreachable_backoff_s", "Probe every "),), "Session · machine-outage-alerts duty",
              _fixed("Once per return"), "Mac stops answering or its switch goes on", ADMISSION),
        Alert(2, "Mac held but idle", "A unit block holds the Mac with no work",
              (_seconds("build_targets", "excluded_notice_seconds.mac"),), "build-queue-alerts duty · holder’s showrunner", _fixed("Once per block"),
              "Block ends", MACHINE_WATCH),
        Alert(3, "Mac idle", LinuxAlias("No ", " job reaches the Mac"), (_seconds("mac_test", "alert_seconds"),),
              "Phone · build-queue-alerts duty", (Setting("mac_test", "repeat_minutes", Unit.MINUTES, "Every "),), "Mac answers",
              "scripts/buildlog/mac_idle.py"),
        Alert(4, "Mac claim idle", "A Mac claim or block is idle", (_minutes("mac_test", "block_warn_minutes"),),
              "Holder", _fixed("Once"), "Work starts", "scripts/mac_test/mac_test.py"),
        Alert(5, "Mac locked", "A Mac step needs the screen", NONE, "Phone", _fixed("Once per subject"),
              "Mac unlocked", "scripts/hana_shot/hana_shot.py"),
        Alert(6, "UPS", "On battery, low battery, replace battery, no contact",
              _fixed("30 s · 30 % · 5 min", "ups.nix override.battery.charge.low"), "Phone", _fixed("Per event"),
              "Power back", "/etc/nixos/modules/linux/ups.nix"),
        Alert(7, "GPU stopped", "Fatal NVIDIA Xid in the journal", NONE, "Phone", _fixed("Once per boot"), "Reboot",
              "/etc/nixos/modules/linux/gpu-watch.nix"),
        Alert(8, "Setup check", "A setup step nix cannot declare fails", _fixed("Every 24 h · Mac 8 h"), "Desktop",
              _fixed("When the list changes"), "Check passes", "/etc/nixos/modules/common/setup-check.nix"),
        Alert(71, "Mac leftovers", "A Mac cleanup leaves processes that did not end", NONE,
              "unrouted-alerts duty", _fixed("Once per set of processes"), "A person ends them",
              "scripts/mac_test/leftover_alert.py"),
        Alert(9, "Mac battery", "No alert exists", NONE, "—", NONE, "—", "—",
              Missing("No program watches the Mac battery.", "A Mac on battery runs down with no notice.",
                      "Add a battery check with a phone notice to the Mac setup check."), Switch.LOCKED),
    )),
    Section("Disk", (
        Alert(DISKS_REPORT_ALERT, "Disks size report missing", "No valid report arrives after the wait",
              (_seconds("disks", DISKS_REPORT_GRACE_KEY),), "Alerts", _fixed("Once per outage"),
              DISKS_REPORT_CLEARS, "scripts/disks/report_health.py", switch=Switch.ALWAYS),
        Alert(10, "Disk floor", "Free space is below the phone line at a buildlog disk check or after a sweep",
              (Setting("lint", "sweep_phone_floor_gib", Unit.GIB), Setting("lint", "sweep_free_floor_percent", Unit.PERCENT)),
              "Check: machine-outage-alerts duty · Sweep: disk-floor-alerts duty · Phone", _fixed("Once per crossing"),
              "Space above floor", SWEEP),
        Alert(11, "Floor lock held", "A sweep holds the floor lock too long",
              (_minutes("lint", "floor_lock_alert_minutes"),), "disk-floor-alerts duty", _fixed("Once per holder"), "Lock released",
              SWEEP),
        Alert(12, "NixOS disk low", "Text approved, no sender since Nov 21", NONE, "Phone", NONE, "—", "—",
              Missing("The phone text has an approval, but no program sends it since Nov 21.",
                      "Low space on NixOS sends no phone notice of its own; the buildlog disk floor check notifies the outage duty.",
                      "Remove the text, or add a sender to the NixOS config."), Switch.LOCKED),
        Alert(13, "Loose folders", "An idle folder with no unsaved work", _fixed("Daily"), "Maker", _fixed("Daily"),
              "Folder removed", "scripts/lint/folder_audit.py"),
        Alert(14, "Producer folder size", "A producer folder passes its limit",
              (Setting("staff", "producer_folder_limit_mb", Unit.MEGABYTES),), "Session", _fixed("Per crossing"),
              "Below limit", "scripts/maintenance/folder_size.py"),
        Alert(49, "Floor holder", "A sweep cannot reach the floor", NONE, "Each holder", _fixed("Once per holder"),
              "Floor reached", SWEEP),
        Alert(50, "Floor out of reach", "A sweep cannot reach the floor",
              (_seconds("lint", "sweep_alert_interval_seconds"),), "disk-floor-alerts duty",
              (Setting("lint", "sweep_alert_interval_seconds", Unit.SECONDS, "Every "),), "Floor reached", SWEEP),
        Alert(51, "Folder walk result", "A disk walk request ends", NONE, "disk-floor-alerts duty", _fixed("Per request"), "—", SWEEP),
        Alert(52, "Sweep failure", "A sweep fails", NONE, "disk-floor-alerts duty", _fixed("Per failure"), "Next good sweep", SWEEP),
        Alert(54, "Mac floor wait", "The Mac floor sweep does not end", (_seconds("mac_test", "floor_sweep_timeout_s"),),
              "—", NONE, "—", "scripts/lib/build_folders.py",
              Missing("A stuck Mac floor sweep is only printed; nobody gets a notice.",
                      "A Mac run waits with no notice when the Mac cleanup does not end.",
                      "Send the timeout to the build-folder-sweep-alerts duty holder from scripts/lib/build_folders.py."), Switch.LOCKED),
    )),
    Section("Builds", (
        Alert(15, "Queue service down", "The build queue service does not answer",
              (_seconds("build_admission", "silence_seconds"),), "build-queue-alerts duty · Phone", _fixed("Once per outage"),
              "Service answers", "scripts/build_queue/admission_client.py"),
        Alert(16, "Queue head stall", "The head build does not start",
              (_minutes("build_admission", "head_stall_alert_minutes"),), "build-queue-alerts duty", _fixed("Once per stall"),
              "Head starts", HEAD_STALL),
        Alert(67, "Head with no client", "A waiting run's queue client stops asking",
              (_seconds("build_admission", "estimate_refresh_seconds", "2 × "),), "Run owner", _fixed("Once per stop"),
              "Client asks again", "scripts/build_queue/admission_service.py"),
        Alert(17, "Self-edit watch", "A director makes many code edits with no hold in force",
              (_minutes("holds", "watch_minutes"),), "Phone", _fixed("Once per episode"), "No counted edit for the watch time",
              "scripts/hooks/post-tool-use-self-edit-watch.py",
              Missing("The watch is security-holds phase 3, and it is not built yet.",
                      "Many self-made code edits send no phone push.",
                      "Build security-holds phase 3, the watch on self-made code edits."), Switch.LOCKED),
        Alert(18, "Nightly gate", "The nightly gate ends or does not run", NONE, "Phone", _fixed("Daily"),
              "Next nightly", "scripts/production/nightly_run.py"),
        Alert(19, "Rust release", "A rust release check ends", NONE, "Phone", _fixed("Per run"), "—",
              "scripts/buildlog/rust_release.py"),
        Alert(20, "main sync failed", "A checkout cannot update to origin/main", NONE, "Session",
              (Setting("send", "main_sync_repeat_minutes", Unit.MINUTES, "Every "),), "Sync works",
              "scripts/lib/main_sync.py"),
        Alert(55, "Queue reading", "The admission reading fails",
              (_seconds("build_admission", "reading_alert_seconds"),), "build-reading-alerts duty", _fixed("Once per outage"),
              "Reading works", ADMISSION),
        Alert(56, "/build space low", "/build free space is below the floor",
              (Setting("build_admission", "free_floor_gib", Unit.GIB),), "build-queue-alerts duty", _fixed("Once per low spell"),
              "Space clear", HEAD_STALL),
        Alert(57, "/build space clear", "/build free space is back above the floor",
              (Setting("build_admission", "free_floor_gib", Unit.GIB),), "build-queue-alerts duty", _fixed("Once per low spell"),
              "—", HEAD_STALL),
        Alert(58, "Placement recovery", "A placement settlement cannot finish", NONE, "build-queue-alerts duty", _fixed("Per case"),
              "Recovered", ADMISSION),
        Alert(59, "Source refusal", "Admission refuses a source", NONE, "build-queue-alerts duty", _fixed("Once per key"),
              "—", "scripts/build_queue/admission_alerts.py"),
        Alert(60, "Memory stop", "earlyoom or the OOM killer stops build steps", NONE, "machine-outage-alerts duty",
              _fixed("Each stop"), "—", "scripts/buildlog/memory_stop.py"),
        Alert(61, "Gate memory stop", "A gate module is stopped for memory", NONE, "gate-alerts duty", _fixed("Each stop"), "—",
              GATE),
        Alert(62, "Gate time limit", "A gate run reaches its time limit", NONE, "Run owner", _fixed("Once per repo"),
              "—", GATE),
        Alert(63, "Nightly build sweep", "The nightly build folder sweep fails", NONE, "build-folder-sweep-alerts duty",
              _fixed("Each failure"), "Next nightly", "scripts/lint/sweep.py"),
        Alert(64, "Kill notice", "A Builds row run is stopped", NONE, "Run owner", _fixed("Each kill"), "—",
              "scripts/build_queue/kill_action.py"),
        Alert(65, "Build hold notices", "A hold starts or ends", NONE, "Holder", _fixed("Per hold"), "Hold released",
              "scripts/build_hold/build_hold.py"),
    )),
    Section("AWS", (
        Alert(21, "Spending limit", "Spend reaches a limit, and new work drains",
              (Setting("aws_target", "daily_limit_usd", Unit.USD, after="/day"),
               Setting("aws_target", "monthly_limit_usd", Unit.USD, after="/month")),
              DutyRoute("aws_target", "notification_recipient"), _fixed("Once per day"), "Next day", LEDGER),
        Alert(22, "AWS Budget", "Monthly spend passes a step",
              (Setting("aws_target", "budget_notice_low_percent", Unit.PERCENT),
               Setting("aws_target", "budget_notice_high_percent", Unit.PERCENT),
               Setting("aws_target", "budget_stop_percent", Unit.PERCENT)),
              "Email", _fixed("Per step"), "Month end", "scripts/aws_target/config.py",
              switch=Switch.LOCKED, locked="AWS Budgets sends this email, not our code."),
        Alert(24, "Billed hours gap", "Billed Spot hours differ from the ledger",
              (Setting("aws_target", "billed_hours_gap_max_ratio", Unit.RATIO),), "aws-cost-changes duty", _fixed("Once per day"), "—",
              "scripts/aws_target/aws_target.py"),
        Alert(25, "Cost read limit", "Paid Cost Explorer reads reach the cap",
              (Setting("aws_target", "paid_calls.cost_explorer.daily_limit", Unit.COUNT, after="/day"),),
              DutyRoute("aws_target", "cost_explorer_change_recipient"),
              _fixed("Once per day"), "Next UTC day", LEDGER),
        Alert(26, "Settled cost changed", "A settled day amount changes",
              (Setting("aws_target", "cost_explorer_unchanged_reads", Unit.COUNT, after=" reads"),),
              DutyRoute("aws_target", "cost_explorer_change_recipient"),
              _fixed("Per change"), "—", LEDGER),
        Alert(73, "Cost read failed", "Two consecutive scheduled AWS cost reads fail", NONE,
              DutyRoute("aws_target", "notification_recipient"),
              _fixed("Per streak"), "Next good scheduled read", LEDGER),
        Alert(74, "Cost read overdue", "A Cost Explorer read is overdue",
              (_IntervalWithTickGrace("aws_target", "cost_explorer_interval_seconds", Unit.SECONDS,
                                      tick=_seconds("aws_target", "account_refresh_interval_seconds")),),
              DutyRoute("aws_target", "notification_recipient"),
              _fixed("Per streak"), "Next recorded read result", LEDGER),
        Alert(27, "Snapshot failed", "AWS refuses the hourly snapshot",
              (_seconds("aws_target", "snapshot_notification_timeout_s"),), "Phone", _fixed("Per streak"),
              "Next snapshot", "scripts/aws_target/aws_target.py"),
        Alert(28, "State backup failed", "The AWS history copy to the Mac fails", NONE, "Phone", _fixed("Once"),
              "Next backup", "scripts/backup/state_backup.py"),
        Alert(66, "AWS machine watch", "AWS starts no run while steps wait. Send at once for a switch, daily limit, or retry limit when no backup can take the run.",
              (_seconds("build_targets", "excluded_notice_seconds"),), "machine-outage-alerts duty", _fixed("Once per outage"),
              "AWS starts a run", MACHINE_WATCH),
        Alert(68, "CPU gate images unavailable", "A gate region has no current CPU gate image, or an AWS read fails",
              (_seconds("aws_target", "cpu_gate_image_check_interval_s", "Check every "),), "aws-gate-faults duty",
              (_seconds("aws_target", "cpu_gate_image_alert_repeat_s", "Every "),),
              "All gate regions have current images", "scripts/aws_target/aws_target.py"),
        Alert(69, "AWS page read failed", "An AWS read on the page fails", NONE,
              DutyRoute("aws_target", "notification_recipient"), _fixed("One group per publish"), "Next good read",
              "scripts/alerts/aws_reads.py"),
        Alert(70, "AWS launch problem", "A launch fails outside capacity, quota, or price limits",
              NONE, DutyRoute("aws_target", "notification_recipient"), _fixed("Per region and type streak"),
              "A confirmed launch in that region and type",
              "scripts/aws_target/launch_watch.py"),
        Alert(77, "AWS service restarted", "The AWS service restarts after a failure", NONE,
              DutyRoute("aws_target", "notification_recipient"), _fixed("Per restart count increase"),
              "The service completes a tick", "scripts/aws_target/aws_target.py"),
    )),
    Section("Accounts and keys", (
        Alert(29, "Low quota", "An account is near its limit", (Setting("showrunners", "threshold_percent", Unit.PERCENT),),
              "Phone · showrunners", _fixed("Once per low spell"), "Quota resets", "scripts/whoami/quota_alert.py"),
        Alert(30, "Claude weekly quota", "Weekly quota is low and will run out before reset",
              (Setting("showrunners", "claude_expiry.alert_percent", Unit.PERCENT),), "Phone",
              _fixed("Once per account per week"), "Weekly quota resets", "scripts/whoami/quota_alert.py"),
        Alert(31, "Mac token login", "The Mac fallback token needs a login", NONE, "Phone", NONE, "Login done",
              "scripts/whoami/token_expiry.py"),
        Alert(32, "Token end dates", "A GitHub runner token end is near",
              (Setting("showrunners", "token_expiry.lead_days", Unit.DAYS),), "Phone", _fixed("Each lead day"),
              "Token renewed", "scripts/whoami/token_expiry.py"),
        Alert(33, "Five-hour limit", "A five-hour usage window is low", NONE, "Showrunners · quota-notices duty",
              _fixed("Once per low spell"), "Window resets", "scripts/whoami/five_hour.py"),
        Alert(34, "GitHub keys cold", "gpg-agent is cold for git or gh", NONE, "Phone", _fixed("Once per subject"),
              "Keys warm", SEND),
        Alert(35, "Login sitting", "A login waits for nate", NONE, "Phone", NONE, "Login done",
              "scripts/accounts/login_sittings.py"),
        Alert(36, "Codex capacity end", "Codex weekly quota is zero, credits off", NONE, "Session", _fixed("Once"),
              "Capacity back", "scripts/production/worker_capacity.py"),
        Alert(75, "Accounts fault", "An Accounts page fault stays",
              (_minutes("accounts", "fault_bug.after_minutes"),), "account-faults duty",
              (Setting("accounts", "fault_bug.repeat_minutes", Unit.MINUTES, before="Every ", after=" while the fault stays"),),
              "After fault_bug.clean_reads_to_close clean reads", "scripts/accounts/account_faults.py"),
    )),
    Section("Sessions", (
        Alert(37, "Permission prompt", "A session waits at a prompt",
              (_seconds("production", "prompt_alert_seconds"),), "Owner · Phone", _fixed("Once per prompt"),
              "Prompt ends", STALL_WATCH),
        Alert(38, "Idle director", "A unit director is idle", (_minutes("showrunners", "stall_minutes"),),
              "Showrunner", _fixed("Once per stretch"), "Work starts", STALL_WATCH),
        Alert(39, "Waste watch", "Agents spend usage waiting",
              (Setting("waste_watch", "alert.max_wait_share", Unit.RATIO),), "Showrunner", _fixed("Per pass"),
              "Below share", "scripts/usage/waste_watch.py"),
        Alert(40, "Restart failed", "A session restart fails", NONE, "Phone", _fixed("Every 24 h"), "Restart done",
              "scripts/agents/stop_resume.py"),
        Alert(41, "Refused or needs go", "A session is refused or waits for a go", NONE, "Phone",
              _fixed("Once per subject"), "Answered", SEND),
        Alert(42, "Unrouted review row", "A review row has no route", NONE,
              DutyRoute("review_links", "unrouted_alert_recipient"), _fixed("Once per row"),
              "Routed", "scripts/production/unrouted_alert.py"),
        Alert(79, "Save failed", "Review or Studio cannot save, or Review cannot load a source",
              NONE, "save-faults duty",
              (Setting("review_links", "save_fault.repeat_minutes", Unit.MINUTES, before="Every ", after=" while failures continue"),),
              "A save succeeds on that page or all failed sources load, disappear or leave Review", "scripts/review_links/review_save_bug.py"),
        Alert(43, "Production backup", "The production backup fails", NONE,
              DutyRoute("production_backup", "failure_alert_recipient"), _fixed("Every 24 h"),
              "Next backup", "scripts/production/log_backup.py"),
        Alert(78, "Vault save stopped", "Two vault saves in a row leave changed text uncommitted", NONE,
              "vault-save-alerts duty", _fixed("Once per reason and staged paths"), "A save commits all text",
              "scripts/maintenance/vault_save.py"),
        Alert(44, "Prompt ledger", "A prompt ledger fault", NONE, DutyRoute("prompt_ledger", "alert_to"),
              NONE, "—", "scripts/lib/prompt_ledger.py"),
        Alert(45, "Local settings key", "A local-only settings key changes", NONE,
              DutyRoute("settings", "local_key_notice_to"), _fixed("Per change"),
              "—", "scripts/settings/local_key_notices.py"),
        Alert(46, "Repeat guard", "One message is sent too often",
              (Setting("send_repeat_guard", "repeat_count", Unit.COUNT, after=" copies"),
               _seconds("send_repeat_guard", "window_seconds")),
              "Sender", NONE, "Window ends", "scripts/message/repeat_guard.py", switch=Switch.ALWAYS),
        Alert(47, "Held news", "nate does not see news in time", _fixed("15 min"), "Phone", _fixed("Once"),
              "nate types", "scripts/message/escalate.py"),
        Alert(48, "Phone silence", "nate is idle", _fixed("Idle time"), "Phone", _fixed("Per change"), "nate active",
              "scripts/notify/auto_silence.py"),
        Alert(72, "Each finished change shows on its item", "A finished change does not show on its List item for checking", NONE,
              DutyRoute("change_review", "change_record_alert_recipient"), _fixed("Once; again for a new missing change"),
              "Each finished change shows on its item", "scripts/production/change_record_alert.py"),
    )),
)


def alerts() -> tuple[Alert, ...]:
    return tuple(alert for section in SECTIONS for alert in section.alerts)
