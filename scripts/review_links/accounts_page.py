"""Render the accounts board on the Hana console Accounts page."""
from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone, tzinfo
from enum import StrEnum
from functools import cache
import html
import json
from math import ceil
import os
import re
from pathlib import Path
from statistics import median
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Literal, TypedDict, cast

LOAD_STARTED_NS = time.time_ns()

from scripts.review_links import accounts_ready
from scripts.accounts import account_colors
from scripts.accounts import account_faults, accounts, login_sittings, moves, next_moves, refusals, role_activity, role_map, session_state
from scripts.accounts.accounts import InvalidQuotaThresholds as InvalidQuotaThresholds
from scripts.hooks import context_usage
from scripts.lib import atomic_file, autocompact, conf, file_lock, models_registry, registry_rows
from scripts.production import development_roles, staff
from scripts.review_links import console_theme, latest_save, page_frame, page_version, review_link, setting_controls
from scripts.review_links.console_paths import CONSOLE_FOLDER
from scripts.review_links.quota_badge import QuotaLevel as QuotaLevel, quota_icon as quota_icon
from scripts.whoami import agent_accounts, github_unlock, quota_alert, run_out, token_expiry
from scripts.whoami.note_file import InvalidAccountLabel, NoResetKnown, NumberedAccountLabel, parse_account_label
# The alias keeps the module apart from this page's quota_state() path function.
from scripts.whoami import quota_state as worker_quota_state

if TYPE_CHECKING:
    from scripts.review_links.console_tune import Refused as Refused, Saved as Saved, SaveFailed as SaveFailed

PAGE_NAME = "accounts.html"
PAGE_PATH = f"/{CONSOLE_FOLDER}/{PAGE_NAME}"
# The child process keeps the status read's stderr capture away from the server's request log.
MOVES_DIALOG = "accounts-moves-dialog"
ROLE_MOVES_DIALOG = "accounts-role-moves-dialog"
FAULTS_DIALOG = "accounts-faults-dialog"
CHILD = (str(Path(__file__).resolve().parents[1] / "lib/py"), "-m", "scripts.review_links.accounts_page")


@dataclass(frozen=True)
class CreditUseSaveFailed:
    """The tune failure and the live credit use read after it."""

    reason: str
    live: agent_accounts.CreditUseSetting | conf.UnavailableValue


@dataclass(frozen=True)
class MoveInProgress:
    """An active move blocks a new Move now request."""


if TYPE_CHECKING:
    @dataclass(frozen=True)
    class MoveCapacityRefused(Refused):
        """The target has an empty quota window for this role."""


@cache
def _move_capacity_refused_type() -> type[MoveCapacityRefused]:
    from scripts.review_links.console_tune import Refused

    @dataclass(frozen=True)
    class CapacityRefused(Refused):
        """The target has an empty quota window for this role."""

    return cast("type[MoveCapacityRefused]", CapacityRefused)


def __getattr__(name: str) -> object:
    """Load action results on first use."""
    if name == "MoveCapacityRefused":
        return _move_capacity_refused_type()
    if name in {"Refused", "Saved", "SaveFailed"}:
        from scripts.review_links import console_tune

        return cast(object, getattr(console_tune, name))
    raise AttributeError(name)


QUOTA_CLEAR_FILE = ".accounts-quota-cleared.json"


@dataclass(frozen=True)
class QuotaAlertSettings:
    warning: int
    urgent: int
    same_window_seconds: int

    def level(self, left: float) -> QuotaLevel:
        if 0 <= left <= self.urgent:
            return QuotaLevel.URGENT
        if self.urgent < left <= self.warning:
            return QuotaLevel.WARNING
        return QuotaLevel.NONE

    def same_weekly_window(self, first_reset: str, second_reset: str) -> bool:
        if not first_reset or not second_reset:
            return first_reset == second_reset
        try:
            first = datetime.fromisoformat(first_reset)
            second = datetime.fromisoformat(second_reset)
        except ValueError:
            return False
        return (first.tzinfo is not None and second.tzinfo is not None
                and abs(first - second).total_seconds() < self.same_window_seconds)


class ClearedQuota(TypedDict):
    level: QuotaLevel
    reset: str


@dataclass(frozen=True)
class QuotaAlert:
    level: QuotaLevel
    left: float
    reset: str

    @property
    def name(self) -> str:
        return f"{self.level.title()}: {round(self.left)}% left"


class NavQuota(TypedDict):
    level: QuotaLevel
    name: str


class UnreadableQuotaState(ValueError):
    """The clear records could not be read or parsed."""


def quota_alert_settings(settings: conf.ConfigRead | None = None) -> QuotaAlertSettings:
    if settings is None:
        settings = conf.read("review_links")
    thresholds = accounts.quota_thresholds(settings)
    return QuotaAlertSettings(thresholds.warning, thresholds.urgent, settings.whole("accounts_quota_same_window_seconds"))


def quota_state(root: Path) -> Path:
    return root / CONSOLE_FOLDER / QUOTA_CLEAR_FILE


def account_label(label: str) -> bool:
    return re.fullmatch(r"(?:claude|codex)[1-9][0-9]*|(?:~)?/[a-zA-Z0-9_./ -]+", label) is not None


def cleared_quotas(path: Path) -> dict[str, ClearedQuota]:
    try:
        return _parse_cleared_quotas(cast(object, json.loads(path.read_text(encoding="utf-8"))))
    except FileNotFoundError:
        return {}
    except OSError as error:
        raise UnreadableQuotaState(f"Cannot read {path}: {error.strerror or 'read failed'}.") from error
    except ValueError as error:
        raise UnreadableQuotaState(f"Invalid quota clear state in {path}.") from error


def _parse_cleared_quotas(value: object) -> dict[str, ClearedQuota]:
    if not isinstance(value, dict):
        raise ValueError("The cleared quota file must contain an object.")
    cleared: dict[str, ClearedQuota] = {}
    for label, entry in cast(dict[str, object], value).items():
        if not account_label(label) or not isinstance(entry, dict):
            raise ValueError("The cleared quota file has an invalid account entry.")
        fields = cast(dict[str, object], entry)
        level, reset = fields.get("level"), fields.get("reset")
        if not isinstance(level, str) or level not in (QuotaLevel.WARNING, QuotaLevel.URGENT) or not isinstance(reset, str):
            raise ValueError("The cleared quota file has an invalid level or reset.")
        if reset and datetime.fromisoformat(reset).tzinfo is None:
            raise ValueError("The quota reset needs a time zone.")
        cleared[label] = {"level": QuotaLevel(level), "reset": reset}
    return cleared


def active_quotas(quotas: Mapping[str, accounts.WeeklyQuota], settings: QuotaAlertSettings,
                  cleared: Mapping[str, ClearedQuota]) -> dict[str, QuotaAlert]:
    alerts: dict[str, QuotaAlert] = {}
    for label, quota in quotas.items():
        level = settings.level(quota.left)
        if level is QuotaLevel.NONE or not account_label(label):
            continue
        reset = quota.resets_at.astimezone(timezone.utc).isoformat() if isinstance(quota.resets_at, datetime) else ""
        receipt = cleared.get(label)
        if (receipt is not None and (not reset or settings.same_weekly_window(receipt["reset"], reset))
                and (receipt["level"] is QuotaLevel.URGENT or receipt["level"] is level)):
            continue
        alerts[label] = QuotaAlert(level, quota.left, reset)
    return alerts


def nav_quota(root: Path) -> NavQuota:
    cleared = cleared_quotas(quota_state(root))
    settings = quota_alert_settings()
    alerts = active_quotas(accounts.stored_weekly_quotas(datetime.now(timezone.utc), source=accounts.AccountsPageUsage()),
                           settings, cleared)
    if not alerts:
        return {"level": QuotaLevel.NONE, "name": ""}
    alert = min(alerts.values(), key=lambda alert: (alert.level is not QuotaLevel.URGENT, alert.left))
    return {"level": alert.level, "name": alert.name}


def is_setting(fields: Mapping[str, list[str]]) -> bool:
    """Find the forms that the server keeps, so that it knows a repeat by its request ID."""
    names = set(fields)
    return names in ({"context_role", "context_tokens"}, {"key", "value"},
                     {"credit_account", "credit_use"}, {"quota_account", "quota_level", "quota_reset"},
                     {"group", "to", "percent", "measure"}, {"group", "to", "reset"}, {"group", "clear"},
                     {"clear_moves"}) or changes_sessions(fields)


UNFINISHED_ACTION = "The console did not finish this action. Read the page, then try again if it is necessary."
MOVE_NOT_STARTED = "The move did not start. Try again."


def changes_sessions(fields: Mapping[str, list[str]]) -> bool:
    """Find the forms that start or stop sessions: Now, Retry, Stop and Move back."""
    names = set(fields)
    return (names in ({"group", "move_now"}, {"retry_move", "member"})
            or names == {"clear_moves"} and any("/" in value for value in fields["clear_moves"]))


def runs_once(fields: Mapping[str, list[str]]) -> bool:
    """Find the forms that change more when they run a second time."""
    return set(fields) == {"group", "clear"} or changes_sessions(fields)


def clear_quota(root: Path, label: str, level: str, reset: str) -> Saved | Refused | SaveFailed:
    """Clear the alert if the request names the current level and window."""
    from scripts.review_links.console_tune import Refused, SaveFailed, Saved

    if not account_label(label) or level not in (QuotaLevel.WARNING, QuotaLevel.URGENT):
        return Refused("Use an account label and a warning or urgent level.")
    path = quota_state(root)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with file_lock.exclusive(path.with_suffix(".lock")):
            cleared = cleared_quotas(path)
            settings = quota_alert_settings()
            current = active_quotas(accounts.stored_weekly_quotas(datetime.now(timezone.utc)), settings, {})
            alert = current.get(label)
            if alert is None or alert.level != level or not settings.same_weekly_window(alert.reset, reset):
                return Refused("The quota alert changed. Read the Accounts page again.")
            receipt = cleared.get(label)
            saved_reset = alert.reset or (receipt["reset"] if receipt is not None else "")
            if (receipt and receipt["level"] is QuotaLevel.URGENT
                    and settings.same_weekly_window(receipt["reset"], saved_reset)):
                return Saved()
            cleared[label] = {"level": alert.level, "reset": saved_reset}
            atomic_file.write_text_atomic(path, json.dumps(cleared, sort_keys=True) + "\n", new_file_mode=0o600)
    except (UnreadableQuotaState, InvalidQuotaThresholds) as error:
        return SaveFailed(str(error))
    except (OSError, ValueError):
        return SaveFailed("The cleared quota could not be saved.")
    return Saved()


def _quota_button(label: str, alert: QuotaAlert) -> str:
    return (f'<button type="button" class="quota-icon" data-quota-level="{alert.level}" '
            + f'data-quota-account="{html.escape(label, quote=True)}" '
            + f'data-quota-reset="{html.escape(alert.reset, quote=True)}" '
            + f'aria-label="{alert.name}" aria-haspopup="dialog" aria-controls="quota-panel" aria-expanded="false">'
            + quota_icon(alert.level) + '</button>')


def save_color(key: str, value: str) -> Saved | Refused | SaveFailed:
    """Validate the color and publish it through this checkout's tune."""
    from scripts.review_links.console_tune import Refused, SaveFailed

    from scripts.lib import waiting_rows

    try:
        if host := waiting_rows.model_color_host(key):
            return Refused(f".{host} is a host override, not a model color.")
        colors = conf.read("statusline").values()
    except (OSError, ValueError) as error:
        return SaveFailed(" ".join(str(error).split()))
    configured = key in colors and (key.startswith(("account.", "model.")) or key in account_colors.ROLE_COLOR_KEYS.values())
    if not configured and not waiting_rows.model_color_key("statusline", key):
        return Refused("The page has no configured color for that key.")
    if not waiting_rows.model_color_value(value):
        return Refused("Use a color in #rrggbb format.")
    from scripts.review_links import console_tune

    return console_tune.publish_setting("statusline", key, value,
        why="The user chose this color with the Accounts page color chooser.",
        user_words=f"{key} set to {value} with Save on the console Accounts page")


def save_credit_use(label: str, on: str) -> Saved | Refused | SaveFailed | CreditUseSaveFailed:
    """Save credit use for one account on the page."""
    from scripts.review_links.console_tune import Refused, SaveFailed, Saved

    from scripts.lib import live_settings

    if on not in ("on", "off"):
        return Refused("Use on or off for credit use.")
    account = live_settings.credit_use_account(label)
    if isinstance(account, InvalidAccountLabel):
        return Refused("The page has no account with that label.")
    known_labels, read_setting = ((accounts.claude_status_labels, agent_accounts.claude_credits_setting)
                                  if account.tool == "claude" else
                                  (accounts.codex_status_labels, agent_accounts.codex_credits_setting))
    try:
        if label not in known_labels():
            return Refused("The page has no account with that label.")
    except (OSError, ValueError) as error:
        return SaveFailed(" ".join(str(error).split()))
    from scripts.review_links import console_tune

    result = console_tune.publish_credit_use(label, on,
        why="The user switched credit use on the console Accounts page.",
        user_words=f"{label} credit use {on} with the switch on the console Accounts page")
    if isinstance(result, Saved):
        return result
    try:
        live = read_setting(label)
    except (OSError, ValueError) as error:
        return CreditUseSaveFailed(result.reason, conf.UnavailableValue(" ".join(str(error).split())))
    return CreditUseSaveFailed(result.reason, live)


def save_next_move_settings(group: str, target: str, percent: str, measure: str) -> Saved | Refused | SaveFailed:
    from scripts.review_links.console_tune import Refused, SaveFailed, Saved

    try:
        value = float(percent)
        next_moves.check_next_move_percent(value)
        quota_measure = next_moves.parse_quota_measure(measure)
    except next_moves.NextMoveError as error:
        return Refused(str(error))
    except ValueError:
        return Refused("next: percent must be from 0 to 100")
    if group not in ("units", "showrunners", "producers", "workers"):
        return Refused("Choose units, showrunners, producers, or workers.")
    try:
        if group == "workers":
            accounts.validate_workers_move_target(target)
        else:
            _ = accounts.claude_account_dir(target)
    except accounts.AccountsError as error:
        return Refused(" ".join(str(error).split()))
    try:
        _ = next_moves.set_first_next_move(group, value, target, measure=quota_measure)
    except (OSError, ValueError) as error:
        return SaveFailed(" ".join(str(error).split()))
    return Saved()


def save_reset_move(group: str, target: str, reset: str, now: datetime | None = None) -> Saved | Refused | SaveFailed:
    """Set the group's first entry to move when the target's weekly quota resets."""
    from scripts.review_links.console_tune import Refused, SaveFailed, Saved

    try:
        at = next_moves.TargetReset(datetime.fromisoformat(reset))
    except (ValueError, next_moves.NextMoveError):
        return Refused("next: the reset time is not valid")
    if at.at <= (now or datetime.now(timezone.utc)):
        return Refused("The reset time has passed. Reload the page.")
    if group not in ("units", "showrunners", "producers"):
        return Refused("Choose units, showrunners, or producers.")
    try:
        _ = accounts.claude_account_dir(target)
    except accounts.AccountsError as error:
        return Refused(" ".join(str(error).split()))
    try:
        _ = next_moves.set_first_next_move(group, 0, target, at_reset=at)
    except (OSError, ValueError) as error:
        return SaveFailed(" ".join(str(error).split()))
    return Saved()


def move_group_now(group: str, target: str) -> Saved | Refused | SaveFailed | MoveInProgress:
    """Start the accounts hand move outside the request."""
    from scripts.review_links.console_tune import Refused, SaveFailed, Saved

    from scripts.agents import stop_resume

    move_group = moves.claude_move_group(group)
    if move_group is None and group != "workers":
        return Refused("Choose units, showrunners, producers, or workers.")
    try:
        if move_group is None:
            accounts.validate_workers_move_target(target)
            directory = None
        else:
            directory = accounts.claude_account_dir(target)
    except accounts.AccountsError as error:
        return Refused(str(error))
    try:
        # A workers move can run for more than an hour, and it changes no other group.
        if any(move.active and move.group != "workers" for move in moves.read_move_progress()):
            return MoveInProgress()
        if (move_group is not None and directory is not None
                and (refusal := accounts.stored_hand_move_capacity_refusal(move_group, target, directory))):
            return _move_capacity_refused_type()(refusal.reason)
        _ = next_moves.read_next_moves()
        program = Path(quota_alert.__file__) if group == "workers" else Path(accounts.__file__)
        _ = stop_resume.detach(["console-group-move", group, target], "move",
                               program=program, initiator=moves.MoveInitiator.CONSOLE)
    except subprocess.CalledProcessError as error:
        reason = cast(object, error.stderr)
        return SaveFailed(reason.strip() if isinstance(reason, str) and reason.strip() else str(error))
    except subprocess.TimeoutExpired as error:
        return SaveFailed(str(error))
    except (OSError, ValueError) as error:
        return SaveFailed(str(error))
    return Saved()


def clear_next_move(group: str) -> Saved | Refused | SaveFailed:
    """Remove the group's first entry and retain later entries."""
    from scripts.review_links.console_tune import Refused, SaveFailed, Saved

    if group not in ("units", "showrunners", "producers", "workers"):
        return Refused("Choose units, showrunners, producers, or workers.")
    try:
        if not any(entry.group == group for entry in next_moves.read_next_moves()):
            return Refused("The group has no next move.")
        next_moves.remove_next_move(group, next_moves.FIRST_GROUP_POSITION)
    except (OSError, ValueError) as error:
        return SaveFailed(" ".join(str(error).split()))
    return Saved()


def clear_moves(batch: str) -> Saved | Refused | SaveFailed:
    """Handle a Moves card action through its same-origin POST form."""
    from scripts.review_links.console_tune import Refused, SaveFailed, Saved

    action, separator, identity = batch.partition("/")
    if separator and action == "stop":
        group = moves.claude_move_group(identity)
        return stop_move(group) if group is not None else Refused("Choose a running group move.")
    if separator and action == "back" and re.fullmatch(r"[a-f0-9]{32}", identity):
        return move_back(identity)
    if batch != "all" and not re.fullmatch(r"[a-f0-9]{32}", batch):
        return Refused("Choose one move or all moves.")
    try:
        _ = moves.clear_moves(None if batch == "all" else batch)
    except moves.ActiveMoveNotCleared as error:
        return Refused(str(error))
    except (OSError, ValueError):
        return SaveFailed("The move could not be cleared.")
    return Saved()


def stop_move(group: accounts.ClaudeGroup) -> Saved | Refused | SaveFailed:
    """Stop the group shown on the progress row."""
    from scripts.review_links.console_tune import Refused, SaveFailed, Saved

    try:
        _ = accounts.stop_group_move(group)
    except (FileNotFoundError, ValueError, accounts.AccountsError) as error:
        return Refused(moves.move_failure_reason(str(error)))
    except (OSError, subprocess.SubprocessError) as error:
        return SaveFailed(moves.move_failure_reason(str(error)))
    return Saved()


def move_back(batch_id: str) -> Saved | Refused | SaveFailed:
    """Start a normal move of the members that moved in this batch."""
    from scripts.review_links.console_tune import Refused, SaveFailed, Saved

    from scripts.agents import stop_resume

    try:
        progress = moves.read_tracked_move(batch_id).progress
        if progress.stopped is None or not progress.stopped.source or not progress.moved_count:
            return Refused("Choose a stopped move with members to move back.")
        _ = stop_resume.detach(["console-move-back", batch_id], "move",
                               program=Path(accounts.__file__), initiator=moves.MoveInitiator.CONSOLE)
    except (FileNotFoundError, ValueError) as error:
        return Refused(moves.move_failure_reason(str(error)))
    except (OSError, subprocess.SubprocessError) as error:
        return SaveFailed(moves.move_failure_reason(str(error)))
    return Saved()


@dataclass(frozen=True)
class AccountsRender:
    content: bytes
    seconds: float
    finished_at: float

    def with_recent_times(self, times: tuple[float, ...]) -> bytes:
        facts = (f'data-page-facts data-render-seconds="{self.seconds:.6f}" '
                 + f'data-read-at="{self.finished_at:.6f}" '
                 + f'data-render-median="{median(times):.6f}" data-render-count="{len(times)}"')
        return self.content.replace(b'data-page-facts', facts.encode(), 1)


def page_url() -> str:
    """Return the fixed Accounts page path for config/console.conf."""
    from scripts.review_links import change_page

    _ = change_page.console_folder(review_link.review_root().resolve())
    return PAGE_PATH


def _spans(spans: list[accounts.BoardSpan], *, attributes: str = "") -> str:
    parts: list[str] = []
    for span in spans:
        color = account_colors.account_color(span.get("color", ""))
        style = f' style="color:{color.css}"' if isinstance(color, account_colors.AccountColor) else ""
        if "color_key" in span:
            style += f' data-color-text="{html.escape(span["color_key"], quote=True)}"'
        parts.append(f'<span{attributes} class="{span["tone"]}{" bold" if span["kind"] == "bold" else ""}"{style}>{html.escape(span["text"])}</span>')
    return "".join(parts)


NextMove = accounts.BoardNextMoveTarget | accounts.NextMovesUnavailable | Literal["unselected", "none", "auto"]
# Label, all models left, color, its tone, Fable left, its tone, weekly reset time, and the shown reset time.
MoveTarget = tuple[str, str, str, accounts.BoardTone, str, accounts.BoardTone, str, str]


def _reset_text(at: datetime, zone: tzinfo) -> str:
    """Show a weekly reset time in the user zone, as the move dialog and the Next cell show it."""
    return next_moves.reset_minute(at).astimezone(zone).strftime(next_moves.RESET_TIME_FORMAT)


def _default_move_measure(group: accounts.ClaudeGroup) -> next_moves.QuotaMeasure:
    if refusals.FABLE_FAMILY in accounts.group_model_families(group):
        return next_moves.QuotaMeasure.FABLE
    return next_moves.QuotaMeasure.ALL_MODELS


def _codex_workers_line(row: accounts.BoardRow, account: accounts.StatusRow) -> bool:
    group = row.get("group")
    return account.tool == "codex" and group is not None and group["group"] == accounts.CODEX_ROLE


def _line_next_move(row: accounts.BoardRow, account: accounts.StatusRow,
                    first: accounts.FirstNextMoveEntries | accounts.NextMovesUnavailable) -> NextMove:
    move = accounts.account_board_next_move(row, first)
    return "auto" if move == "none" and _codex_workers_line(row, account) else move


def _next_cell(row: accounts.BoardRow, account: accounts.StatusRow, move: NextMove,
               labels: dict[str, accounts.BoardSpan], zone: tzinfo, *, pair_text: str = "") -> str:
    """Render the selected group's target or the reason this line has no target."""
    if row["cells"]["label"] and row["cells"]["label"][0]["text"] == "total":
        return ""
    editable = row.get("group")
    if move == "unselected":
        return ('<span class="next-muted next-minus" title="Not the selected account for a role">'
                + page_frame.icon_svg("minus") + '</span>')
    target = move.label if isinstance(move, accounts.BoardNextMoveTarget) else ""
    pair_tip = (f"pair-auto-{account.label}", pair_text) if pair_text else None
    content = _next_text(move, labels, zone, pair_tip=pair_tip)
    if editable:
        group = editable["group"]
        default_measure = (f' data-move-default-measure="{_default_move_measure(group).value}"'
                           if group != "workers" and move == "none" else "")
        auto = " data-move-auto" if _codex_workers_line(row, account) else ""
        content += (f'<button type="button" class="next-button" data-next-button data-next-target="{html.escape(target, quote=True)}" '
                    + f'data-move-account="{html.escape(editable["account"], quote=True)}" data-move-group="{group}"{auto}{default_measure} '
                    + f'aria-label="Choose the next account for {group}" aria-haspopup="dialog" aria-expanded="false">'
                    + page_frame.icon_svg("chevron-down") + '</button>')
    return content


def _next_text(move: accounts.BoardNextMoveTarget | accounts.NextMovesUnavailable | Literal["none", "auto"],
               labels: dict[str, accounts.BoardSpan], zone: tzinfo, *, pair_tip: tuple[str, str] | None = None) -> str:
    """Render a next move target or state as text, without the move control."""
    if isinstance(move, accounts.BoardNextMoveTarget):
        name = _spans([labels.get(move.label, accounts.BoardSpan(text=move.label, tone="default", kind="bold"))])
        if isinstance(move.at_reset, next_moves.TargetReset):
            title = html.escape(f"Moves when {move.label} resets, {_reset_text(move.at_reset.at, zone)}", quote=True)
            name += f' <span class="next-muted" title="{title}">at reset</span>'
        return name
    if isinstance(move, accounts.NextMovesUnavailable):
        return '<span class="next-muted" title="' + html.escape(move.reason, quote=True) + '">unavailable</span>'
    if move == "none":
        return '<span class="next-muted">none</span>'
    if pair_tip is not None:
        target, description = pair_tip
        return _tip_target(target, "next-muted", "", move, description)
    return f'<span class="next-muted" title="Codex workers move between the Codex accounts by themselves">{move}</span>'


def _next_sort_value(move: NextMove) -> str | None:
    if isinstance(move, accounts.BoardNextMoveTarget):
        return move.label.casefold()
    if isinstance(move, accounts.NextMovesUnavailable):
        return "unavailable"
    return None if move == "unselected" else move


def _legacy_workers_target(reading: accounts.StatusReading) -> str:
    """Resolve the default Claude account for the saved workers choice."""
    if reading.legacy_workers_target is not None:
        return reading.legacy_workers_target
    try:
        selected = accounts.account_for_unscoped_launch(os.environ, prepare=False)
    except accounts.AccountsError:
        return ""
    return selected.label if isinstance(selected, accounts.NamedAccount) else accounts.home_account_label("claude")


def _swatch(spans: list[accounts.BoardSpan]) -> str:
    if not spans or "color_key" not in spans[0]:
        return ""
    name = html.escape(spans[0]["text"], quote=True)
    color = account_colors.account_color(spans[0].get("color", ""))
    css = color.css.lower() if isinstance(color, account_colors.AccountColor) else ""
    background = f' style="background:{css}"' if css else ""
    key = html.escape(spans[0]["color_key"], quote=True)
    return (f'<button type="button" class="color-swatch" data-color-key="{key}" '
            + f'data-color-name="{name}" data-saved-color="{css}"{background} '
            + f'aria-label="Change {name} color" aria-haspopup="dialog" data-window-place="color:{key}"></button>')


def _sort_heading(column: accounts.BoardColumn, default: str, descending_columns: tuple[str, ...],
                  *, sort_field: str = "", label_markup: str = "") -> str:
    key = column["key"]
    if not key:
        return f'<th class="{column["align"]}"></th>'
    direction = "ascending" if key == default else "none"
    descending = " data-sort-descending" if key in descending_columns else ""
    label = html.escape(column["heading"])
    arrow = '<span class="sort-arrow" aria-hidden="true">▲</span>'
    word = label_markup or label
    content = arrow + word if column["align"] == "right" else word + arrow
    return (f'<th class="{column["align"]}" data-{sort_field or default}-sort="{html.escape(key, quote=True)}"'
            + f' tabindex="0" aria-sort="{direction}"{descending}>'
            + f'<span class="sort-label">{content}</span></th>')


SortValue = str | float | None
SortValues = dict[str, SortValue]
# Keep the saved sort key for the weekly reset date.
ACCOUNT_SORT_KEYS = {"weekly reset": "resets", "resets": "reset count"}
ACCOUNT_COLUMNS = tuple(
    accounts.BoardColumn(key=ACCOUNT_SORT_KEYS.get(heading, heading),
                         heading=heading, align="right" if align == "right" else "left")
    for heading, align in (
        ("", "left"), ("account", "left"), ("", "left"), ("left", "right"), ("Fable left", "right"),
        ("used / hour", "right"), ("empty at", "right"), ("role", "left"), ("", "left"), ("next", "left"),
        ("weekly reset", "right"), ("resets", "right"), ("Fable resets", "right"), ("credits", "right"), ("enabled", "left"),
    )
)
ROLE_ACTIVITY_COLUMNS = ("busy", "idle", "total")
CODE_MODE_COLUMN = "code mode"
ROLE_COUNT_COLUMNS = (*ROLE_ACTIVITY_COLUMNS, CODE_MODE_COLUMN)
DOCUMENT_ROLES = ("designer", "reviewer")
# Paused and exited sessions are not running. They have no column: a warning icon after the role total names them.
NOT_RUNNING_STATES: tuple[Literal["paused", "exited"], ...] = ("paused", "exited")
BUSY_LINE_HEADING = "busy, last 24 h"
ROLE_COLUMNS = (
    *(accounts.BoardColumn(key=key, heading=key, align="left")
      for key in ("role", "", BUSY_LINE_HEADING, "account")),
    *(accounts.BoardColumn(key=key, heading=key, align="right") for key in ROLE_COUNT_COLUMNS),
)
MAX_CONTEXT_COLUMN = accounts.BoardColumn(key="max context", heading="max context", align="right")
CONTEXT_MIN = 200_000
CONTEXT_STEP = 25_000
CONTEXT_RESERVE = context_usage.OUTPUT_RESERVE_TOKENS + context_usage.PRECOMPUTE_RESERVE_TOKENS
CONTEXT_ROLES_BY_LABEL: dict[str, models_registry.CompactRole] = {f"{role}s": role for role in models_registry.COMPACT_ROLES}
# Claude compaction records since Dec 2 show this window for sessions without a saved row.
CLAUDE_DEFAULT_CONTEXT_WINDOW = 400_000
CONTEXT_DEFAULT_TRIGGER = context_usage.trigger_tokens(CLAUDE_DEFAULT_CONTEXT_WINDOW)
CONTEXT_DEFAULT_TIP = (f"Claude default: no saved value. Claude's {CLAUDE_DEFAULT_CONTEXT_WINDOW:,} window "
                       f"compacts at about {CONTEXT_DEFAULT_TRIGGER:,}")
CONTEXT_MAX = CONTEXT_MIN + (autocompact.HIGHEST - CONTEXT_RESERVE - CONTEXT_MIN) // CONTEXT_STEP * CONTEXT_STEP


@dataclass(frozen=True)
class RoleContextWindows:
    windows: Mapping[models_registry.CompactRole, int]

    @classmethod
    def from_registry(cls, text: str) -> RoleContextWindows:
        windows: dict[models_registry.CompactRole, int] = {}
        for role, value in models_registry.checked_compact_windows(text).items():
            if value != autocompact.AUTO:
                window = context_usage.parse_window(value)
                if window is None:
                    raise ValueError(f"Cannot read the max context for {role}.")
                windows[role] = window
        return cls(windows)


class RoleCountsOnly(StrEnum):
    REPORT = "role counts without account controls"


@dataclass(frozen=True)
class ContextWindowSaved:
    role: models_registry.CompactRole
    window: models_registry.CompactWindow
    notice: str = ""


def _context_receipt(role: models_registry.CompactRole) -> Path:
    return review_link.review_root() / f".context-publication-{role}.json"


def context_notice(role: models_registry.CompactRole, window: int) -> str:
    """Return the publication warning for the current limit of this role."""
    try:
        fields = cast(dict[str, object], json.loads(_context_receipt(role).read_text(encoding="utf-8")))
    except FileNotFoundError:
        return ""
    notice = fields.get("notice")
    return notice if fields.get("window") == window and isinstance(notice, str) else ""


def save_context(role: str, tokens: str) -> ContextWindowSaved | Refused | SaveFailed:
    from scripts.review_links.console_tune import Refused, SaveFailed

    if role not in models_registry.COMPACT_ROLES:
        return Refused("Choose a role for max context.")
    try:
        requested: models_registry.CompactWindow
        if tokens == autocompact.AUTO:
            requested = models_registry.AutomaticWindow.AUTO
        else:
            if re.fullmatch(r"[0-9]{6}", tokens) is None:
                return Refused("Choose a max context in whole thousands.")
            trigger = int(tokens)
            if not CONTEXT_MIN <= trigger <= CONTEXT_MAX or trigger % 1_000:
                return Refused(f"Choose a max context from {CONTEXT_MIN // 1_000}k to {CONTEXT_MAX // 1_000}k in whole thousands.")
            requested = trigger + CONTEXT_RESERVE
        saved = models_registry.save_compact_window(role, requested)
        window = RoleContextWindows.from_registry(saved.text).windows.get(role, models_registry.AutomaticWindow.AUTO)
        if window is models_registry.AutomaticWindow.AUTO and requested is not models_registry.AutomaticWindow.AUTO:
            raise ValueError(f"The registry has no saved max context for {role}.")
        limit = 0 if window is models_registry.AutomaticWindow.AUTO else window
        receipt = _context_receipt(role)
        notice = ""
        if saved.publication is models_registry.RegistryPublication.UNCONFIRMED:
            notice = f"Max context is saved locally. Publication failed. {saved.detail}"
            atomic_file.write_text_atomic(receipt, json.dumps({"window": limit, "notice": notice}), new_file_mode=0o600)
        elif saved.changed or saved.publication is models_registry.RegistryPublication.SHARED:
            receipt.unlink(missing_ok=True)
        else:
            notice = context_notice(role, limit)
        return ContextWindowSaved(role, window, notice)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return SaveFailed(f"Max context could not be saved. {error}")


# The busy line of each role, in SVG pixels: the line area, then the hour labels under it.
BUSY_LINE_WIDTH = 288
BUSY_LINE_HEIGHT = 22
BUSY_LINE_TOTAL_HEIGHT = 35
BUSY_LINE_LABEL_PX = 9
BUSY_LINE_EDGE = 4
BUSY_LINE_TICK = 4
BUSY_LINE_LABEL_HOURS = 3
# The statusline.conf key of the codex pair row tint, and the strength of that tint over the card.
PAIR_TINT_KEY = "background.codex-pair"
PAIR_TINT_PERCENT = 12
ACCOUNT_DETAIL_COLUMNS = "1,0,2,3,4,5,6,10,11,12,13,14"
DASH = '<span class="next-muted">—</span>'


def _sort_orders(values: list[SortValues], descending: tuple[str, ...]) -> dict[str, list[int]]:
    orders: dict[str, list[int]] = {}
    for key in values[0] if values else ():
        present = [(value, index) for index, row in enumerate(values) if (value := row[key]) is not None]
        missing = [index for index, row in enumerate(values) if row[key] is None]
        for reverse in (False, True):
            ranked = sorted(present, key=lambda pair: pair[0], reverse=(key in descending) != reverse)
            orders[key + ("-reverse" if reverse else "")] = [index for _, index in ranked] + missing
    return orders


def _split_card(title: str, name: str, default: str, columns: Sequence[accounts.BoardColumn],
                rows: list[str], orders: dict[str, list[int]] | dict[str, list[accounts.AccountRowPlacement]],
                *, descending: tuple[str, ...] = (), unsorted: tuple[str, ...] = (),
                sort_field: str = "", attributes: str = "", after: str = "",
                heading_markup: Mapping[str, str] | None = None) -> str:
    headings = heading_markup or {}
    head = "".join(f'<th class="{column["align"]}">{headings.get(column["key"], html.escape(column["heading"]))}</th>'
                   if column["key"] in unsorted else _sort_heading(column, default, descending, sort_field=sort_field)
                   for column in columns)
    orders_json = html.escape(json.dumps(orders), quote=True)
    return (f'<section class="card" data-sort-table="{name}" data-sort-default="{default}" '
            f'data-sort-orders="{orders_json}"{attributes}><h2>{title}</h2><div class="scroll">'
            f'<table class="{name}-table" aria-label="{title}"><thead><tr>{head}</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>{after}</section>')


def _cell(content: str, css: str = "left", *, title: str = "") -> str:
    tooltip = f' title="{html.escape(title, quote=True)}"' if title else ""
    return f'<td class="{css}"{tooltip}>{content}</td>'


def _forecast_dash(reason: str) -> str:
    return f'<span title="{reason}">{DASH}</span>'


def _shown_lines(lines: list[accounts.BoardRow]) -> list[accounts.BoardRow]:
    """Keep the spare line when the account has no live role."""
    roles = [line["cells"]["roles"][0]["text"] for line in lines]
    if all(role == "spare" or role in development_roles.TEST_KINDS for role in roles):
        return lines
    return [line for line, role in zip(lines, roles, strict=True) if role != "spare"]


def _shown_moves(reading: accounts.StatusReading, rows_by_account: dict[str, list[accounts.BoardRow]],
                 facts: Mapping[str, accounts.StatusRow]) -> dict[str, list[NextMove]]:
    """Show auto on spare Codex lines when the selected Codex line shows auto."""
    moves: dict[str, list[NextMove]] = {
        label: [_line_next_move(line, facts[label], reading.first_next_moves) for line in _shown_lines(lines)]
        for label, lines in rows_by_account.items()}
    if any("auto" in row_moves for row_moves in moves.values()):
        for label, row_moves in moves.items():
            for index, line in enumerate(_shown_lines(rows_by_account[label])):
                if (row_moves[index] == "unselected" and facts[label].tool == "codex"
                        and line["cells"]["roles"][0]["text"] in (accounts.CODEX_ROLE, "spare")):
                    row_moves[index] = "auto"
    return moves


def _joined(names: Sequence[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _pair_text(pair: Sequence[accounts.StatusRow]) -> str:
    """The user's words for the Codex accounts that take the workers in turn."""
    # Only a known 0% on every account says there is no availability; an unknown value makes no claim.
    empty = all(isinstance(row.weekly_left_percent, (int, float)) and row.weekly_left_percent <= 0 for row in pair)
    working = next((row.label for row in pair if accounts.CODEX_ROLE in row.selected_roles), None)
    now = ("No account has availability. " if empty else f"{working} is working right now. " if working else "")
    mode = "self-actualizing" if worker_quota_state.no_worker_mode() else "working workers"
    return f"{_joined([row.label for row in pair])} alternate when available. {now}We are in {mode} mode."


def _tip_target(target_id: str, css: str, attributes: str, content: str, text: str) -> str:
    """A focusable target whose tooltip text is also its accessible description, in a hidden element next to it."""
    target = html.escape(target_id, quote=True)
    return (f'<span class="{css}" id="{target}"{attributes} tabindex="0" aria-describedby="{target}-tip" data-tip>'
            f'{content}</span><span id="{target}-tip" hidden>{html.escape(text)}</span>')


def _pair_tint(colors: Mapping[str, str]) -> str:
    color = account_colors.account_color(colors.get(PAIR_TINT_KEY, ""))
    if not isinstance(color, account_colors.AccountColor):
        return ""
    return f' style="background:color-mix(in srgb,{color.css} {PAIR_TINT_PERCENT}%,transparent)"'


def _weekly_reset_ready(row: accounts.StatusRow) -> bool:
    if row.has_running_claude_session or any(isinstance(count, accounts.RoleSessionCounts) and (count.busy or count.idle)
                                            for count in row.role_counts):
        return True
    if row.tool == "codex":
        return isinstance(row.codex_work_readiness, agent_accounts.CodexWorkAvailable)
    return isinstance(row.weekly_left_percent, (int, float)) and row.weekly_left_percent > 0


def weekly_reset_orange_weight(position: float) -> float:
    """Return the orange weight for a reset position from zero to one."""
    if position <= 0.25:
        return 2 * position
    return 0.5 + (position - 0.25) * (0.5 / 0.75)


def _weekly_reset_attributes(reading: accounts.StatusReading) -> dict[str, str]:
    scale_end = max(
        (row.resets_at for row in reading.rows
         if row.weekly_left_percent == 0 and all(role == "spare" for role in row.roles)
         and isinstance(row.resets_at, datetime) and row.resets_at > reading.checked_at
         and (row.tool == "claude" or row.codex_weekly_freshness is accounts.CodexWeeklyFreshness.FRESH)),
        default=reading.checked_at,
    )
    span = scale_end - reading.checked_at
    attributes: dict[str, str] = {}
    for row in reading.rows:
        if _weekly_reset_ready(row):
            attributes[row.label] = ' class="weekly-reset-ready"'
        elif isinstance(row.resets_at, datetime) and row.resets_at > reading.checked_at:
            exhausted = (isinstance(row.codex_work_readiness, agent_accounts.CodexWorkExhausted) if row.tool == "codex"
                         else isinstance(row.weekly_left_percent, (int, float)) and row.weekly_left_percent <= 0)
            if exhausted:
                position = min(1.0, (row.resets_at - reading.checked_at) / span) if span else 1.0
                orange_weight = 100 * weekly_reset_orange_weight(position)
                attributes[row.label] = (f' class="weekly-reset-exhausted"'
                                         f' style="--reset-orange-weight:{orange_weight:.8g}%"')
    return attributes


def _account_name(row: accounts.StatusRow, spans: list[accounts.BoardSpan]) -> str:
    login = row.login
    try:
        _ = login.encode("utf-8")
    except UnicodeEncodeError:
        login = ""
    target = "account-login-" + html.escape(row.label, quote=True)
    text_id = target + "-text"
    description = html.escape(login or "No email in the login record", quote=True)
    name = _spans(spans, attributes=f' id="{target}" data-login-trigger tabindex="0" aria-description="{description}"')
    copy_icons = page_frame.COPY_ICONS.replace("\n", " ")
    copy = (f'<button type="button" data-copy-text="{text_id}">{copy_icons}'
            '<span data-copy-label aria-live="polite">Copy</span></button>') if login else ""
    return (f'{name}<template><span class="tooltip account-login-tooltip" hidden>'
            f'<span id="{text_id}">{description}</span>{copy}</span></template>')


def _claude_credit_cell(credits: agent_accounts.ClaudeCreditUsage | agent_accounts.NoClaudeCreditReading) -> str:
    if isinstance(credits, agent_accounts.NoClaudeCreditReading):
        return "—"
    if credits.provider_use is agent_accounts.ClaudeProviderCreditUse.DISABLED:
        return "off"
    if credits.provider_use is agent_accounts.ClaudeProviderCreditUse.UNKNOWN:
        return "—"
    if credits.credits_can_pay is agent_accounts.ClaudeCreditsCanPay.NO:
        return "on · cannot pay"
    parts = ["on"]
    if not isinstance(credits.balance_usd, agent_accounts.ClaudeCreditAmountUnavailable):
        parts.append(f"${credits.balance_usd:,.2f} left")
    if not isinstance(credits.spent_usd, agent_accounts.ClaudeCreditAmountUnavailable):
        spent = f"${credits.spent_usd:,.2f} spent"
        if not isinstance(credits.limit_usd, agent_accounts.ClaudeCreditAmountUnavailable):
            spent += f" of ${credits.limit_usd:,.2f}"
        parts.append(spent)
    return " · ".join(parts)


def _usage_rate_title(rate: run_out.PageUsageRate | run_out.CreditUsageRate, zone: tzinfo) -> str:
    def stamp(at: datetime) -> str:
        return at.astimezone(zone).strftime(quota_alert.WEEKLY_EMPTY_FORMAT)

    if isinstance(rate, run_out.WholeWindowRate):
        start, end = stamp(rate.usage.first_reading_at), stamp(rate.usage.last_reading_at)
        return f"Whole last hour: readings from {start} to {end}."
    if isinstance(rate, run_out.LastStepRate):
        start, end = stamp(rate.usage.first_reading_at), stamp(rate.usage.last_reading_at)
        return f"No rise in the last hour. Since the last rise: readings from {start} to {end}."
    if isinstance(rate, run_out.CreditUsageRate):
        start, end = stamp(rate.usage.first_reading_at), stamp(rate.usage.last_reading_at)
        return f"Credit readings from {start} to {end}."
    if isinstance(rate, run_out.PartialWindowRate):
        minutes = rate.usage.duration.total_seconds() / 60
        detail = f"Partial data: {round(minutes)} min of readings since {stamp(rate.since)}"
        if isinstance(rate.prior, run_out.LastKnownRate):
            sources = [f"{source.points_per_hour:.1f}%/hour from {source.role} on {source.account.label}"
                       for source in rate.prior.sources]
            detail += f", mixed with last known good {_joined(sources)}"
        return detail + "."
    if isinstance(rate, run_out.LastKnownRate):
        sources = [f"{source.role} used {source.points_per_hour:.1f}%/hour on {source.account.label} until {stamp(source.until)}"
                   for source in rate.sources]
        return f"Last known good: {'. '.join(sources)}."
    return ""


def _empty_cell(run_out_time: run_out.RunOut, zone: tzinfo, now: datetime, *,
                tone: accounts.BoardTone, title: str = "") -> str:
    if isinstance(run_out_time, run_out.RunOutAt):
        empty = run_out_time.at
        label = accounts.compact_account_time(empty, zone, now)
        tooltip = f' title="{html.escape(title, quote=True)}"' if title else ""
        return f'<time datetime="{empty.isoformat()}" class="{tone}"{tooltip}>{label}</time>'
    reasons = {
        run_out.RunOutWithoutTime.NO_USAGE_RATE: "No usage rate is available.",
        run_out.RunOutWithoutTime.NO_CURRENT_BALANCE: "No current weekly reading is available.",
        run_out.RunOutWithoutTime.ALREADY_EMPTY: "The weekly quota is used up.",
        run_out.RunOutWithoutTime.NO_CREDIT_BALANCE: "No current credit balance is available.",
        run_out.RunOutWithoutTime.UNLIMITED_CREDITS: "Credits have no limit.",
        run_out.RunOutWithoutTime.CREDITS_EMPTY: "The paid credits are used up.",
        run_out.RunOutWithoutTime.BEYOND_CALENDAR: "The forecast is beyond the supported calendar range.",
    }
    return _forecast_dash(" ".join(filter(None, (reasons[run_out_time], title))))


def _current_credits(row: accounts.StatusRow) -> run_out.CurrentCreditBalance:
    if row.credits == "unlimited":
        return run_out.UnlimitedCreditBalance()
    if isinstance(row.credits, (int, float)) and isinstance(row.credit_read_at, datetime):
        return run_out.CreditReading(row.credit_read_at, row.credits)
    return run_out.CreditBalanceUnavailable()


def _has_reading_since_session_start(row: accounts.StatusRow, inputs: accounts.AccountUsageRateInputs,
                                     current: run_out.Reading | run_out.WeeklyReadingUnavailable) -> bool:
    start = row.running_since
    if not isinstance(start, datetime):
        return False
    start = start.replace(microsecond=0)
    history, label = inputs.history, row.label
    current_times = (current.at if isinstance(current, run_out.Reading) else None,
                     row.credit_read_at, row.claude_credit_read_at)
    if any(isinstance(at, datetime) and start <= at <= inputs.now for at in current_times):
        return True
    return any(start <= reading.at <= inputs.now
               for series in (history.weekly, history.credits, history.claude_spend)
               for reading in series.get(label, ()))


@dataclass(frozen=True)
class ClaudeEmptyForecast:
    empty: run_out.RunOut
    title: str


def _claude_empty_forecast(row: accounts.StatusRow, weekly: run_out.RunOut, title: str,
                           inputs: accounts.AccountUsageRateInputs,
                           reset: datetime | NoResetKnown) -> ClaudeEmptyForecast:
    credits = row.claude_credits
    if (not isinstance(row.claude_credit_use, agent_accounts.CreditsOn)
            or not isinstance(credits, agent_accounts.ClaudeCreditUsage)
            or credits.provider_use is not agent_accounts.ClaudeProviderCreditUse.ENABLED
            or credits.credits_can_pay is agent_accounts.ClaudeCreditsCanPay.NO
            or credits.balance_usd == 0
            or (isinstance(reset, datetime) and isinstance(weekly, run_out.RunOutAt) and weekly.at >= reset)):
        return ClaudeEmptyForecast(weekly, title)
    continuation = "Credits pay for work after the weekly allowance runs out."
    spend = run_out.claude_credit_spend(credits.limit_usd, credits.spent_usd)
    if (isinstance(spend, run_out.NoClaudeCreditSpend) or not isinstance(row.claude_credit_read_at, datetime)
            or (not isinstance(weekly, run_out.RunOutAt) and weekly is not run_out.RunOutWithoutTime.ALREADY_EMPTY)):
        return ClaudeEmptyForecast(weekly, " ".join(filter(None, (title, continuation))))
    credit_end = run_out.claude_credit_run_out(inputs.history.claude_spend.get(row.label, []),
        run_out.ClaudeSpendReading(row.claude_credit_read_at, spend), inputs.now,
        reported_balance=credits.balance_usd, lookback=inputs.lookback,
        weekly_empty=weekly.at if isinstance(weekly, run_out.RunOutAt) else inputs.now)
    if isinstance(credit_end, run_out.RunOutAt):
        return ClaudeEmptyForecast(credit_end, continuation + " The forecast uses the available credit and recent spend.")
    if credit_end is run_out.RunOutWithoutTime.CREDITS_EMPTY:
        return ClaudeEmptyForecast(weekly, title)
    return ClaudeEmptyForecast(weekly, " ".join(filter(None, (title, continuation))))


def _shown_weekly_left(row: accounts.StatusRow, current: run_out.Reading | run_out.WeeklyReadingUnavailable,
                       reset: datetime | NoResetKnown, points_per_hour: float | None,
                       readings: Sequence[run_out.Reading], now: datetime) -> float | None:
    """Give the weekly percent left to show, estimated between whole readings when a rate is known."""
    if not isinstance(row.weekly_left_percent, (int, float)):
        return None
    if points_per_hour is None or not run_out.is_current_weekly_reading(current, now, reset):
        return float(row.weekly_left_percent)
    return run_out.estimated_weekly_left(readings, current, points_per_hour, now)


def _shown_fable_left(row: accounts.StatusRow, measured_left: float, inputs: accounts.AccountUsageRateInputs) -> float:
    measured = round(measured_left, 1)
    observation = row.fable_observation_time
    if not isinstance(observation, accounts.FableObservationTime) or not isinstance(observation.reset, datetime):
        return measured
    reset = observation.reset
    current = run_out.Reading(observation.at, 100 - measured_left)
    if not run_out.is_current_weekly_reading(current, inputs.now, reset):
        return measured
    history = [entry.reading for entry in inputs.history.fable.get(row.label, [])
               if entry.reset == reset and entry.reading.at >= reset - run_out.WEEK]
    rate = run_out.observed_quota_rate(history, current, inputs.now, lookback=inputs.lookback,
                                      last_rise_reach=inputs.last_rise_reach)
    if isinstance(rate, run_out.NoUsageRate):
        return measured
    estimated = run_out.estimated_weekly_left(history, current, rate.points_per_hour, inputs.now)
    return round(estimated, 1)


def _quota_percent_span(text: str, left: float, tone: accounts.BoardTone,
                        thresholds: accounts.QuotaThresholds | conf.UnavailableValue,
                        *, dim_title: str = "") -> str:
    css = f"{tone} fable-dim" if dim_title else tone
    title = f' title="{dim_title}"' if dim_title else ""
    style = ""
    if tone == "success":
        style = ' style="color:var(--quota-green)"'
    elif tone == "warning" and isinstance(thresholds, accounts.QuotaThresholds) and left > thresholds.warning:
        green = 100 * (left - thresholds.warning) / (thresholds.green_at - thresholds.warning)
        style = f' style="color:color-mix(in srgb,var(--quota-green) {green:.8g}%,var(--warning))"'
    return f'<span class="{css}"{title}{style}>{html.escape(text)}</span>'


FABLE_DIM_LEFT_KEY = "accounts_fable_dim_left_percent"
FABLE_DIM_TITLE = "Dimmed: this account has {limit}% or less left."


def _accounts_table(reading: accounts.StatusReading, rows_by_account: dict[str, list[accounts.BoardRow]],
                    labels: dict[str, accounts.BoardSpan], alerts: Mapping[str, QuotaAlert],
                    colors: Mapping[str, str],
                    role_arrivals: Sequence[run_out.RoleArrival], *, thresholds: accounts.QuotaThresholds | conf.UnavailableValue,
                    pilot_groups: Sequence[str] = (), move_targets: bool = False, account_settings: conf.ConfigRead,
                    page_settings: conf.ConfigRead) -> str:
    settings = account_settings
    fable_dim_left = page_settings.whole(FABLE_DIM_LEFT_KEY)
    now = reading.checked_at
    rate_inputs = accounts.read_account_usage_rate_inputs(reading.rows, now, account_config=settings,
                                                         role_arrivals=role_arrivals,
                                                         history_source=accounts.RateHistorySource.PAGE)
    rows: list[str] = []
    values: list[SortValues] = []
    labels_in_row_order: list[str] = []
    facts = {row.label: row for row in reading.rows}
    reset_attributes = _weekly_reset_attributes(reading)
    moves = _shown_moves(reading, rows_by_account, facts)
    pair = [facts[label] for label, row_moves in moves.items() if "auto" in row_moves]
    pair_text = _pair_text(pair) if len(pair) > 1 else ""
    pair_row = f' class="auto-pair"{_pair_tint(colors)}' if pair_text else ""
    workers_picker = isinstance(reading.first_next_moves, accounts.FirstNextMoveEntries) and any(
        line.get("group", {}).get("group") == accounts.CODEX_ROLE
        for lines in rows_by_account.values() for line in lines)
    targets: list[MoveTarget] = []
    move_refusals: dict[str, dict[accounts.ClaudeGroup, str]] = {}
    role_families = {group: accounts.hand_move_model_families(group) for group in accounts.CLAUDE_GROUPS} if any(
        row.tool == "claude" and row.fable_left_percent == 0 and row.weekly_left_percent != 0
        for row in reading.rows) else {}
    workers_targets: list[MoveTarget] = []
    scheduled_targets: list[MoveTarget] = []
    for label, lines in rows_by_account.items():
        row, cells = facts[label], lines[0]["cells"]
        dot = "Current reading" if cells["dot"][0]["tone"] == "success" else "Reading unavailable or stale"
        measured_left_tone = cells["left"][0]["tone"]
        fable = row.fable_left_percent if row.tool == "claude" and isinstance(row.fable_left_percent, (int, float)) else None
        shown_fable = _shown_fable_left(row, fable, rate_inputs) if fable is not None else None
        fable_left = f"{shown_fable:.1f}%" if shown_fable is not None else "—"
        if shown_fable == 0 and fable is not None and fable > 0:
            fable_left = "<0.1%"
        fable_text = "" if row.tool == "codex" else DASH
        fable_tone = accounts.weekly_left_tone(shown_fable, thresholds) if shown_fable is not None else "default"
        if shown_fable is not None:
            dim = (isinstance(row.weekly_left_percent, (int, float)) and row.weekly_left_percent <= fable_dim_left)
            fable_text = _quota_percent_span(fable_left, shown_fable, fable_tone, thresholds,
                                            dim_title=FABLE_DIM_TITLE.format(limit=fable_dim_left) if dim else "")
        reset_count = row.limit_reset_count if isinstance(row.limit_reset_count, int) else None
        reset_count_text = DASH if reset_count is None else str(reset_count)
        fable_count = row.fable_reset_count if row.tool == "claude" and isinstance(row.fable_reset_count, int) else None
        fable_count_text = DASH if fable_count is None else str(fable_count)
        current, reset = accounts.weekly_rate_reading(row)
        empty_title = ""
        if (row.tool == "codex" and row.use_credits and row.weekly_left_percent == 0
                and run_out.is_current_weekly_reading(current, now, reset)):
            credit = run_out.credit_forecast(rate_inputs.history.credits.get(label, []), _current_credits(row),
                                           now, lookback=rate_inputs.lookback)
            forecast, empty = credit.rate, credit.empty
            rate = forecast.credits_per_hour if isinstance(forecast, run_out.CreditUsageRate) else None
            rate_unit = " credits"
            until_reset = "paid credits last"
        else:
            forecast = accounts.account_usage_rate(label, now, account_config=settings, inputs=rate_inputs)
            empty = run_out.weekly_run_out(forecast, reset, current, now)
            rate = None if isinstance(forecast, run_out.NoUsageRate) else forecast.points_per_hour
            rate_unit = "%"
            until_reset = "quota lasts"
        if isinstance(empty, run_out.RunOutAt):
            if not isinstance(reset, datetime):
                empty_title = "The weekly reset time is unavailable."
            elif empty.at >= reset:
                empty_title = f"At this rate, {until_reset} until the weekly reset."
        if row.tool == "claude":
            claude_empty = _claude_empty_forecast(row, empty, empty_title, rate_inputs, reset)
            empty, empty_title = claude_empty.empty, claude_empty.title
        weekly_left = _shown_weekly_left(row, current, reset, rate if rate_unit == "%" else None,
                                         rate_inputs.history.weekly.get(label, []), now)
        if not _has_reading_since_session_start(row, rate_inputs, current):
            forecast, rate, empty_title = run_out.NoUsageRate(), None, ""
            if isinstance(empty, run_out.RunOutAt):
                empty = run_out.weekly_run_out(forecast, reset, current, now)
        empty_text = _empty_cell(empty, reading.zone, now, tone=measured_left_tone, title=empty_title)
        rate_text = f"{rate:.1f}{rate_unit}" if rate is not None else _forecast_dash("No usage rate is available.")
        if weekly_left is None:
            weekly_text = "".join(span["text"] for span in cells["left"])
            left = _spans(cells["left"])
            left_tone = measured_left_tone
        else:
            weekly_text = f"{weekly_left:.1f}%"
            if weekly_text == "0.0%" and isinstance(row.weekly_left_percent, (int, float)) and row.weekly_left_percent > 0:
                weekly_text = "<0.1%"
            shown_weekly = round(weekly_left, 1)
            left_tone = accounts.weekly_left_tone(shown_weekly, thresholds)
            left = _quota_percent_span(weekly_text, shown_weekly, left_tone, thresholds)
        if alert := alerts.get(label):
            left = _quota_button(label, alert) + left
        rate_title = _usage_rate_title(forecast, reading.zone)
        credit_sort = row.credits
        credit_use = row.use_credits
        credit_title = ""
        if row.tool == "claude":
            claude_credits = row.claude_credits
            credit_use = isinstance(row.claude_credit_use, agent_accounts.CreditsOn)
            credits = _claude_credit_cell(claude_credits)
            credit_sort = accounts.StatusUnavailable()
            if isinstance(claude_credits, agent_accounts.ClaudeCreditUsage):
                amount = claude_credits.balance_usd
                if isinstance(amount, agent_accounts.ClaudeCreditAmountUnavailable):
                    amount = claude_credits.spent_usd
                if not isinstance(amount, agent_accounts.ClaudeCreditAmountUnavailable):
                    credit_sort = amount
                if isinstance(row.claude_credit_read_at, datetime):
                    credit_title = "Read " + row.claude_credit_read_at.astimezone(reading.zone).strftime(quota_alert.WEEKLY_EMPTY_FORMAT)
        else:
            credits = _spans(cells["credits"])
        account_values: SortValues = {
            "account": label.casefold(),
            "left": weekly_left,
            "Fable left": shown_fable, "used / hour": rate,
            "empty at": empty.at.timestamp() if isinstance(empty, run_out.RunOutAt) else None,
            "resets": reset.timestamp() if isinstance(reset, datetime) else None, "reset count": reset_count,
            "Fable resets": fable_count,
            "credits": float("inf") if credit_sort == "unlimited" else
            credit_sort if isinstance(credit_sort, (int, float)) else None,
            "enabled": 1 if credit_use else None,
        }
        if row.tool == "claude":
            empty_families: frozenset[refusals.ModelFamily] = frozenset({refusals.FABLE_FAMILY}) if fable == 0 else frozenset()
            denied: dict[accounts.ClaudeGroup, str] = {
                group: refusal.reason for group in accounts.CLAUDE_GROUPS
                if (refusal := accounts.hand_move_capacity_refusal(group, label, row.weekly_left_percent == 0,
                                                                   empty_families, role_families.get(group, frozenset())))
            }
            if denied:
                move_refusals[label] = denied
        workers_target = workers_picker and accounts.has_move_target(label, row.tool)
        scheduled_target = move_targets and (workers_target or accounts.has_move_target(label, row.tool))
        if row.tool == "claude" or workers_target or scheduled_target:
            color = account_colors.account_color(labels[label].get("color", ""))
            weekly_reset = row.resets_at if isinstance(row.resets_at, datetime) and row.resets_at > now else None
            target: MoveTarget = (label, weekly_text,
                                  color.css if isinstance(color, account_colors.AccountColor) else "", left_tone,
                                  fable_left if row.tool == "claude" else "", fable_tone,
                                  weekly_reset.isoformat() if weekly_reset else "",
                                  _reset_text(weekly_reset, reading.zone) if weekly_reset else "")
            if row.tool == "claude":
                targets.append(target)
            if workers_target:
                workers_targets.append(target)
            if scheduled_target:
                scheduled_targets.append(target)
        name = _account_name(row, cells["label"])
        fable_cell = _cell(fable_text, "right fable-positive" if fable is not None and fable > 0 else "right")
        if isinstance(row.weekly_left_percent, accounts.WeeklyNotReadSince):
            dot = html.escape(accounts.weekly_unread_text(row, row.weekly_left_percent, reading.zone, now,
                                                          account_config=settings))
            left = f'<span class="weekly-unread">{dot}</span>'
            fable_cell = _cell("", "right")
            rate_text = rate_title = empty_text = ""
        account_start = (
            _cell(f'<span title="{dot}" aria-label="{dot}">{_spans(cells["dot"])}</span>')
            + f'<td class="left" data-account-name>{name}</td>'
            + _cell(_swatch(cells["label"])) + _cell(left, "right") + fable_cell
            + _cell(rate_text, "right", title=rate_title) + _cell(empty_text, "right")
        )
        try:
            account = parse_account_label(label)
        except ValueError:
            account = InvalidAccountLabel(label)
        enabled = (setting_controls.switch(f"Credit use for {label}", on=credit_use,
                    binding=setting_controls.SwitchData(setting_controls.SwitchHook.CREDIT_ACCOUNT, label))
                   if isinstance(account, NumberedAccountLabel) and account.tool == row.tool and account.label == label
                   else _spans(cells["enabled"]))
        reset_span_attributes = reset_attributes.get(label, ' class="weekly-reset-unknown"')
        reset_text = f'<span{reset_span_attributes}>{_spans(cells["resets"])}</span>'
        account_end = (_cell(reset_text, "right") + _cell(reset_count_text, "right") + _cell(fable_count_text, "right")
                       + _cell(credits, "right", title=credit_title) + _cell(enabled))
        for index, line in enumerate(_shown_lines(lines)):
            spans = line["cells"]["roles"]
            visible_role = [span for span in spans if span["text"] != " ✓"] if spans[0]["text"] != "spare" else []
            role = visible_role[0]["text"] if visible_role else ""
            move = moves[label][index]
            pair_description = pair_text if move == "auto" else ""
            rows.append(f'<tr{pair_row if pair_description else ""} data-account-row="{html.escape(label, quote=True)}">'
                        + (account_start if index == 0 else _cell("") + '<td class="left" data-account-name></td>'
                           + _cell("") + _cell("", "right") * 4)
                        + _cell(_spans(visible_role)) + _cell(_swatch(visible_role))
                        + _cell(_next_cell(line, row, move, labels, reading.zone, pair_text=pair_description), "left next-cell")
                        + (account_end if index == 0 else _cell("", "right") * 4 + _cell("")) + "</tr>")
            values.append({**account_values, "role": role.casefold() or None, "next": _next_sort_value(move)})
            labels_in_row_order.append(label)
    steps = "".join(f"<li>{html.escape(note.removeprefix('* '))}</li>" for note in reading.hand_steps)
    targets_json = html.escape(json.dumps(targets), quote=True)
    refusals_json = html.escape(json.dumps(move_refusals), quote=True)
    workers_targets_json = html.escape(json.dumps(workers_targets), quote=True)
    scheduled_targets_json = html.escape(json.dumps(scheduled_targets), quote=True)
    first = reading.first_next_moves
    percent = next_moves.format_next_move_percent(next_moves.console_next_move_percent())
    # A reset entry uses the default threshold and measure for the percent choice.
    # After the saved reset time passes, the dialog offers the target's next reset.
    next_settings: dict[next_moves.NextMoveGroup, list[str]] | None = None
    if isinstance(first, accounts.FirstNextMoveEntries):
        next_settings = {}
        for group, entry in first.entries.items():
            if isinstance(entry, next_moves.ClaudeGroupMove) and isinstance(entry.at_reset, next_moves.TargetReset):
                at = entry.at_reset.at
                reset_fields = [at.isoformat(), _reset_text(at, reading.zone)] if at > now else ["", ""]
                next_settings[group] = [percent, _default_move_measure(entry.group).value, *reset_fields]
            else:
                measure = entry.measure if isinstance(entry, next_moves.ClaudeGroupMove) else next_moves.QuotaMeasure.ALL_MODELS
                next_settings[group] = [next_moves.format_next_move_percent(entry.at_percent), measure.value, "", ""]
                if isinstance(entry, next_moves.WorkersMove) and next_moves.target_label(entry) == "claude":
                    next_settings[group].append(_legacy_workers_target(reading))
    settings_json = html.escape(json.dumps(next_settings), quote=True)
    pilot_next = f' data-pilot-next-groups="{html.escape(" ".join(pilot_groups), quote=True)}"' if pilot_groups else ""
    descending = ("credits", "enabled")
    orders = {
        key: [accounts.AccountRowPlacement(index=index, details=offset == 0
               or labels_in_row_order[index] != labels_in_row_order[order[offset - 1]])
              for offset, index in enumerate(order)]
        for key, order in _sort_orders(values, descending).items()
    }
    return _split_card("Accounts", "accounts", "account", ACCOUNT_COLUMNS, rows, orders,
                       descending=descending,
                       attributes=(f' data-detail-columns="{ACCOUNT_DETAIL_COLUMNS}"'
                                   + f' data-move-refusals="{refusals_json}"'
                                   + f' data-move-percent="{percent}" data-move-targets="{targets_json}"'
                                   + f' data-workers-targets="{workers_targets_json}" data-next-settings="{settings_json}"'
                                   + f' data-scheduled-targets="{scheduled_targets_json}"'
                                   + pilot_next),
                       after=f'<h2>Steps for you</h2><ul class="hand-steps">{steps}</ul>' if steps else "")


def _count_tooltip(cell_id: str, value: str, lines: Sequence[str],
                   attribute: Literal["data-model-sessions", "data-role-counts"]) -> str:
    tooltip = html.escape("\n".join(lines), quote=True)
    label = html.escape(value + ": " + ", ".join(lines), quote=True)
    return (f' id="{html.escape(cell_id, quote=True)}" tabindex="0" aria-label="{label}"'
            f' {attribute}="{tooltip}"')


def _role_count_total(assignments: list[tuple[str, accounts.BoardRow]], key: str) -> int | None:
    counts = [line["cells"][key][0]["text"] for _, line in assignments]
    return sum(int(count) for count in counts) if counts and all(count.isdecimal() for count in counts) else None


def _role_count_cell(row_id: str, assignments: list[tuple[str, accounts.BoardRow]], key: str,
                     *, show_breakdown: bool, after: str = "") -> str:
    if not assignments:
        return _cell(after, "right")
    total = _role_count_total(assignments, key)
    value = str(total) if total is not None else "unknown" if key == "total" else ""
    attributes = ""
    if show_breakdown:
        lines = [f"{label}: {line['cells'][key][0]['text'] or 'unknown'}" for label, line in assignments]
        attributes = _count_tooltip(f"role-count-{row_id}-{key}", value or key, lines, "data-role-counts")
    return f'<td class="right"{attributes}>{value}{after}</td>'


def _role_code_mode_cell(row_id: str, names: Sequence[str]) -> str:
    value = str(len(names))
    if not names:
        return _cell(value, "right")
    listed = ", ".join(sorted(names, key=lambda name: (name.casefold(), name)))
    tip = _tip_target(f"role-count-{row_id}-code-mode", "", "", value, f"{value} in code mode ({listed})")
    return _cell(tip, "right")


NotRunningNames = dict[str, list[str]]


def _not_running(role: str, assignments: list[tuple[str, accounts.BoardRow]],
                 facts: Mapping[str, accounts.StatusRow]) -> tuple[Counter[str], NotRunningNames]:
    """The count of each not-running state of one role, and the local names in that state."""
    counts: Counter[str] = Counter()
    names: NotRunningNames = {state: [] for state in NOT_RUNNING_STATES}
    for label, line in assignments:
        named = facts[label].named_sessions_by_role.get(role, ()) if label in facts else ()
        for state in NOT_RUNNING_STATES:
            if (count := line["cells"][state][0]["text"]).isdecimal():
                counts[state] += int(count)
                names[state].extend(item.name for item in named if item.state == state)
    return counts, names


def _not_running_text(counts: Counter[str], names: NotRunningNames) -> str:
    """For example "2 not running: 1 paused (tile), 1 exited (names unknown)"; no session not running gives ""."""
    parts: list[str] = []
    for state in NOT_RUNNING_STATES:
        if not (count := counts[state]):
            continue
        known = sorted(names[state], key=lambda name: (name.casefold(), name))[:count]
        unknown = count - len(known)
        # A peer machine sends counts without names; never guess them.
        missing = [] if not unknown else ["names unknown"] if not known else [
            f"{unknown} {'name' if unknown == 1 else 'names'} unknown"]
        parts.append(f"{count} {state} ({', '.join([*known, *missing])})")
    return f"{counts.total()} not running: " + ", ".join(parts) if parts else ""


def _not_running_slot(cell_id: str, text: str, icon: str) -> str:
    """A fixed slot after the total keeps the totals aligned; it holds the icon when sessions are not running."""
    content = _tip_target(cell_id, "not-running", ' role="img" aria-label="not running"', icon, text) if text else ""
    return f'<span class="not-running-slot">{content}</span>'


def _role_assignment_order(assignment: tuple[str, accounts.BoardRow]) -> tuple[int, str]:
    label, line = assignment
    total = line["cells"]["total"][0]["text"]
    return (-int(total) if total.isdecimal() else 0, label)


def _less(spans: list[accounts.BoardSpan], count: int | None) -> list[accounts.BoardSpan]:
    """The count spans less a count that the row does not show; a count that is not a number stays."""
    if not count or not spans or not (text := spans[0]["text"]).isdecimal():
        return spans
    return [{**spans[0], "text": str(max(int(text) - count, 0))}, *spans[1:]]


def _role_counts(row_id: str, assignments: list[tuple[str, accounts.BoardRow]], not_running: str, icon: str,
                 *, show_breakdown: bool) -> str:
    cells: list[str] = []
    for key in ROLE_ACTIVITY_COLUMNS:
        after = _not_running_slot(f"role-not-running-{row_id}", not_running, icon) if key == "total" else ""
        cells.append(_role_count_cell(row_id, assignments, key, show_breakdown=show_breakdown, after=after))
    return "".join(cells)


def _busy_line(role: str, color: str, samples: Sequence[role_activity.RoleBusySample],
               now: datetime, zone: tzinfo) -> str:
    """The role's busy count over the last 24 hours, one point per pixel column at most.

    A sample without the role, or a time gap longer than role_activity.SAMPLE_GAP, breaks the line.
    """
    start = now - role_activity.WINDOW
    window = role_activity.WINDOW.total_seconds()
    column_time = role_activity.WINDOW / BUSY_LINE_WIDTH
    top = max([1, *(sample.busy[role] for sample in samples if role in sample.busy)])
    # Each segment holds (column, count) points; a column ends at its x, and it keeps its largest count.
    segments: list[list[tuple[int, int]]] = []
    gap = True
    previous: datetime | None = None
    for sample in samples:
        count = sample.busy.get(role)
        if previous is not None and sample.at - previous > role_activity.SAMPLE_GAP:
            gap = True
        previous = sample.at
        if count is None:
            gap = True
            continue
        column = min(BUSY_LINE_WIDTH, max(1, -(-(sample.at - start) // column_time)))
        if gap:
            segments.append([])
            gap = False
        points = segments[-1]
        if points and points[-1][0] == column:
            points[-1] = (column, max(points[-1][1], count))
        else:
            points.append((column, count))
    lines = ""
    for points in segments:
        text = [f"{column:.1f},{BUSY_LINE_HEIGHT - 1 - count / top * (BUSY_LINE_HEIGHT - 2):.1f}" for column, count in points]
        # A lone point repeats, so the round cap draws it as a dot.
        lines += f'<polyline points="{" ".join(text * 2 if len(text) == 1 else text)}"/>'
    marks: list[str] = []
    hour = start.astimezone(zone).replace(minute=0, second=0, microsecond=0).astimezone(timezone.utc) + timedelta(hours=1)
    while hour <= now:
        x = (hour - start).total_seconds() / window * BUSY_LINE_WIDTH
        local = hour.astimezone(zone).hour
        marks.append(f'<text x="{x:.1f}" y="{BUSY_LINE_TOTAL_HEIGHT - 3}">{local}</text>'
                     if local % BUSY_LINE_LABEL_HOURS == 0 else
                     f'<line class="busy-tick" x1="{x:.1f}" x2="{x:.1f}" y1="{BUSY_LINE_HEIGHT + 2}" '
                     + f'y2="{BUSY_LINE_HEIGHT + 2 + BUSY_LINE_TICK}"/>')
        hour += timedelta(hours=1)
    return (f'<svg class="busy-line" width="{BUSY_LINE_WIDTH}" height="{BUSY_LINE_TOTAL_HEIGHT}" '
            f'viewBox="{-BUSY_LINE_EDGE} 0 {BUSY_LINE_WIDTH + 2 * BUSY_LINE_EDGE} {BUSY_LINE_TOTAL_HEIGHT}" '
            f'role="img" aria-label="{html.escape(role, quote=True)} busy sessions, last 24 hours">'
            f'<line class="busy-base" x1="0" x2="{BUSY_LINE_WIDTH}" y1="{BUSY_LINE_HEIGHT - .5}" y2="{BUSY_LINE_HEIGHT - .5}"/>'
            f'<g fill="none" stroke="{color or "currentColor"}" stroke-width="1.5" stroke-linejoin="round" '
            f'stroke-linecap="round">{lines}</g>{"".join(marks)}</svg>')


def _context_cell(label: str, context: RoleContextWindows | RoleCountsOnly) -> str:
    if isinstance(context, RoleCountsOnly):
        return ""
    role = CONTEXT_ROLES_BY_LABEL.get(label)
    if role is None:
        return _cell("", "right")
    return _context_cell_markup(role, context.windows.get(role))


def _context_cell_markup(role: models_registry.CompactRole, current: int | None) -> str:
    label = f"{role}s"
    window = CLAUDE_DEFAULT_CONTEXT_WINDOW if current is None else current
    value = context_usage.trigger_tokens(window)
    shown = (value + 500) // 1_000
    text = f"{shown}k"
    tip = CONTEXT_DEFAULT_TIP if current is None else f"Saves {window:,} so the session compacts at {value:,}"
    saved_window = "" if current is None else str(current)
    saved = _tip_target(f"context-value-{label}", "context-value",
                        f' data-context-value="{saved_window}"', text, tip)
    draft_value = shown * 1_000
    draft_tip = (CONTEXT_DEFAULT_TIP if current is None
                 else f"Saves {draft_value + CONTEXT_RESERVE:,} so the session compacts at {draft_value:,}")
    draft_tokens = autocompact.AUTO if current is None else str(value)
    draft = _tip_target(f"context-draft-{label}", "context-value",
                        f' data-context-draft="{draft_tokens}" aria-live="polite"', text, draft_tip)
    at_min = " disabled" if value <= CONTEXT_MIN else ""
    at_max = " disabled" if value >= CONTEXT_MAX else ""
    default_disabled = " disabled" if current is None else ""
    save_disabled = " disabled" if current is not None and not CONTEXT_MIN <= draft_value <= CONTEXT_MAX else ""
    return (f'<td class="right" data-context-cell="{role}">' + saved + f'<div data-context-editor="{role}">'
                 + f'<button type="button" class="mv-action" data-context-step="-1"'
                 + f' aria-label="Decrease max context for {label}"{at_min}>−</button>'
                 + draft
                 + f'<button type="button" class="mv-action" data-context-step="1"'
                 + f' aria-label="Increase max context for {label}"{at_max}>+</button>'
                 + f'<button type="button" class="mv-action" data-context-default{default_disabled}>'
                 + f'Default ({(CONTEXT_DEFAULT_TRIGGER + 500) // 1_000}k)</button>'
                 + f'<button type="button" class="mv-action" data-context-save{save_disabled}>Save</button></div></td>')


def with_saved_context(page: bytes, role: models_registry.CompactRole, window: models_registry.CompactWindow) -> bytes:
    """Update the cached cell for one confirmed save."""
    before, cell, remainder = page.partition(f'<td class="right" data-context-cell="{role}">'.encode())
    if not cell:
        return page
    current = None if window is models_registry.AutomaticWindow.AUTO else window
    return before + _context_cell_markup(role, current).encode() + remainder.partition(b"</td>")[2]


def _roles_table(reading: accounts.StatusReading, groups: dict[str, list[tuple[str, accounts.BoardRow]]],
                 labels: dict[str, accounts.BoardSpan], selected: dict[str, tuple[str, ...]],
                 total: accounts.BoardRow, colors: dict[str, str],
                 samples: Sequence[role_activity.RoleBusySample], context: RoleContextWindows | RoleCountsOnly) -> str:
    context_column = isinstance(context, RoleContextWindows)
    rows: list[str] = []
    values: list[SortValues] = []
    placements: list[list[accounts.AccountRowPlacement]] = []
    facts = {row.label: row for row in reading.rows}
    role_names = sorted(set(groups) | set(accounts.CLAUDE_GROUPS) | {accounts.CODEX_ROLE})
    # With no worker capacity, show zero counts for the worker and document roles.
    no_capacity: set[str] = {accounts.CODEX_ROLE, *DOCUMENT_ROLES} if worker_quota_state.no_worker_mode() else set()
    counted = {role: [] if role in no_capacity else groups.get(role, []) for role in role_names}
    code_mode_names = {role: [session.name for label, _ in assignments
                              for session in facts[label].named_sessions_by_role.get(role, ())
                              if session.in_code_mode] for role, assignments in counted.items()}
    not_running = {role: _not_running(role, counted[role], facts) for role in role_names}
    all_counts = sum((counts for counts, _ in not_running.values()), Counter[str]())
    all_names = {state: [name for _, names in not_running.values() for name in names[state]]
                 for state in NOT_RUNNING_STATES}
    all_text = _not_running_text(all_counts, all_names)
    icon = page_frame.icon_svg("triangle-alert") if all_text else ""
    for role in role_names:
        if role in no_capacity:
            values.append({"role": role.casefold(), "account": None,
                           **{key: 0 for key in ROLE_COUNT_COLUMNS}})
            placements.append([accounts.AccountRowPlacement(index=len(rows), details=True)])
            role_span = [accounts.board_role_span(role, colors)]
            color = account_colors.account_color(role_span[0].get("color", ""))
            zero = "".join(_cell("0" + (_not_running_slot(f"role-not-running-{role}", "", icon) if key == "total" else ""),
                                 "right") for key in ROLE_COUNT_COLUMNS)
            rows.append("<tr>" + _cell(_spans(role_span)) + _cell(_swatch(role_span)) + _context_cell(role, context)
                        + _cell(_busy_line(role, color.css if isinstance(color, account_colors.AccountColor) else "", samples,
                                           reading.checked_at, reading.zone), "left busy-cell")
                        + _cell('<span class="next-muted">no capacity</span>')
                        + zero + "</tr>")
            continue
        assignments = groups.get(role, [])
        selected_assignment = next((item for item in assignments if role in selected[item[0]]), None)
        role_span = (selected_assignment or assignments[0])[1]["cells"]["roles"][:1] if assignments else [
            accounts.board_role_span(role, colors)]
        if role in development_roles.TEST_KINDS:
            families = {facts[label].tool for label, _ in assignments}
            routed = sorted(label for family in ("claude", "codex")
                            if family in families and (label := role_map.reserved_test_label(reading.test_routes, family)))
            name = (", ".join(_spans([accounts.account_label_span(label, colors)]) for label in routed)
                    or '<span class="inactive">no account</span>')
            account_value = ", ".join(routed).casefold() or None
        elif selected_assignment is None:
            name = '<span class="inactive">no account</span>'
            account_value = None
        else:
            label, line = selected_assignment
            name = _spans([labels[label], *(span for span in line["cells"]["roles"][1:] if span["text"] != " ✓")])
            account_value = label.casefold()
        other_accounts = [item for item in assignments if item is not selected_assignment
                          and item[1]["cells"]["total"][0]["text"] not in ("", "0")]
        # Keep the account breakdown when an unassigned role uses a single row.
        show_breakdown = selected_assignment is None and len(other_accounts) == 1
        if selected_assignment is not None:
            primary = [selected_assignment]
        elif len(other_accounts) <= 1:
            primary, other_accounts = assignments, []
        else:
            primary = []
        count_cells = _role_counts(role, primary, _not_running_text(*_not_running(role, primary, facts)),
                                   icon, show_breakdown=show_breakdown)
        code_mode = code_mode_names[role]
        values.append({"role": role.casefold(), "account": account_value,
                       **{key: _role_count_total(assignments, key) for key in ROLE_ACTIVITY_COLUMNS},
                       CODE_MODE_COLUMN: len(code_mode)})
        color = account_colors.account_color(role_span[0].get("color", ""))
        line_color = color.css if isinstance(color, account_colors.AccountColor) else ""
        group_rows = [accounts.AccountRowPlacement(index=len(rows), details=True)]
        placements.append(group_rows)
        rows.append("<tr>" + _cell(_spans(role_span)) + _cell(_swatch(role_span)) + _context_cell(role, context)
                    + _cell(_busy_line(role, line_color, samples, reading.checked_at, reading.zone), "left busy-cell")
                    + _cell(name) + count_cells
                    + _role_code_mode_cell(role, code_mode) + "</tr>")
        for label, line in sorted(other_accounts, key=_role_assignment_order):
            account_span = labels[label].copy()
            _ = account_span.pop("color_key", None)
            row_id = f"{role}-{label}"
            detail = [(label, line)]
            count_cells = _role_counts(row_id, detail, _not_running_text(*_not_running(role, detail, facts)), icon,
                                       show_breakdown=line["cells"]["total"][0]["text"] == "unknown")
            group_rows.append(accounts.AccountRowPlacement(index=len(rows), details=False))
            rows.append("<tr>" + _cell("") * 2 + (_cell("", "right") if context_column else "")
                        + _cell("") + _cell(_spans([account_span])) + count_cells
                        + _cell("", "right") + "</tr>")
    cells = total["cells"]
    left_out = [assignment for role in no_capacity for assignment in groups.get(role, [])]
    rows.append('<tr data-summary>' + _cell(_spans(cells["label"])) + _cell("") * (4 if context_column else 3)
                + "".join(_cell(_spans(_less(cells[key], _role_count_total(left_out, key)))
                                + (_not_running_slot("role-not-running-total", all_text, icon)
                                   if key == "total" else ""), "right")
                          for key in ROLE_ACTIVITY_COLUMNS)
                + _role_code_mode_cell("total", [name for names in code_mode_names.values() for name in names])
                + "</tr>")
    orders = {key: [row for index in order for row in placements[index]]
              for key, order in _sort_orders(values, ROLE_COUNT_COLUMNS).items()}
    if not context_column:
        return _split_card("Roles", "roles", "role", ROLE_COLUMNS, rows, orders, descending=ROLE_COUNT_COLUMNS,
                           unsorted=(BUSY_LINE_HEADING,), attributes=' data-detail-columns="0,1,2"')
    heading = ('<button type="button" data-context-edit aria-label="Edit max context"'
               + ' title="Edit max context" aria-pressed="false">' + page_frame.EDIT_PENCIL + '</button> max context')
    columns = (*ROLE_COLUMNS[:2], MAX_CONTEXT_COLUMN, *ROLE_COLUMNS[2:])
    return _split_card("Roles", "roles", "role", columns, rows, orders, descending=ROLE_COUNT_COLUMNS,
                       unsorted=(BUSY_LINE_HEADING, MAX_CONTEXT_COLUMN["key"]), attributes=' data-detail-columns="0,1,2,3"',
                       heading_markup={MAX_CONTEXT_COLUMN["key"]: heading})


def board(reading: accounts.StatusReading, alerts: Mapping[str, QuotaAlert] | None = None, *,
          role_arrivals: Sequence[run_out.RoleArrival] = ()) -> str:
    """Render the account and role report without the context editor."""
    return _board(reading, alerts, role_arrivals, RoleCountsOnly.REPORT)


class DocumentJobDisplay(StrEnum):
    LIVE_ROLES = "live roles"


def _move_form_document_jobs(reading: accounts.StatusReading, record: staff.StaffSnapshot) -> accounts.LocalRoleSessions:
    observed = reading.local_sessions
    if isinstance(observed, accounts.LocalSessionsNotObserved):
        observed = accounts.LocalRoleSessions({}, {}, reading.session_inputs, (), (), reading.claude_registry_unreadable,
                                              frozenset())
    counts = observed.counts.copy()
    models = observed.models.copy()
    names = observed.model_session_names.copy()
    jobs = observed.document_workers.copy()
    for row in reading.rows:
        folder = Path(row.folder).expanduser()
        observed_workers = observed.counts.get((folder, "workers"), {})
        worker_states: dict[str, session_state.SessionState] = {
            identity: state for identity, state in observed_workers.items() if identity in jobs
        }
        test_states = observed.counts.get((folder, "test_worker"), {}).copy()
        live_states: dict[str, session_state.SessionState] = {
            session["session"]: session["state"] for session in row.sessions
        }
        for identity, state in (observed_workers | test_states | live_states).items():
            member = record.by_current_session(identity)
            if member is None or member.kind not in ("worker", "test_worker"):
                continue
            test_worker = member.kind == "test_worker"
            if not test_worker and identity not in live_states:
                continue
            name = record.name_with_runner(member)
            names[folder, identity] = name
            if not test_worker:
                _ = models.pop((folder, identity), None)
            if (folder, identity) not in models:
                for model, model_sessions in row.model_names_by_role.get("workers", {}).items():
                    if isinstance(model, accounts.ObservedSessionModel) and name in model_sessions.names:
                        models[folder, identity] = model
            if identity not in jobs and isinstance(member.role, staff.KnownWorkerRole):
                role = member.role.value.removeprefix("astra-")
                if role == "designer" or role == "reviewer":
                    jobs[identity] = accounts.DocumentJobSession(role, name)
            if test_worker:
                test_states[identity] = state
                _ = worker_states.pop(identity, None)
            else:
                worker_states[identity] = state
                _ = test_states.pop(identity, None)
        counts[folder, "workers"] = worker_states
        if test_states or (folder, "test_worker") in counts:
            counts[folder, "test_worker"] = test_states
    return replace(observed, counts=counts, models=models, model_session_names=names, document_workers=jobs)


def _document_role_row(row: accounts.StatusRow, observed: accounts.LocalRoleSessions, *,
                       classify_live_workers: bool = False) -> accounts.StatusRow:
    unreadable_claude = row.tool == "claude" and observed.claude_registry_unreadable
    if unreadable_claude and not classify_live_workers:
        return row
    names = row.named_sessions_by_role.copy()
    models = row.models_by_role.copy()
    model_names = row.model_names_by_role.copy()
    roles = list(row.roles)
    counts = [row.role_counts[index] if index < len(row.role_counts) else accounts.NoRoleCount()
              for index in range(len(roles))]
    folder = Path(row.folder).expanduser()
    ordinary = observed.counts.get((folder, "workers"), {}).copy()
    separate_roles = (*DOCUMENT_ROLES, *development_roles.TEST_KINDS)
    separated = {role: observed.counts[folder, role].copy() for role in separate_roles
                 if (folder, role) in observed.counts}
    for identity, job in observed.document_workers.items():
        if identity in ordinary:
            separated.setdefault(job.role, {})[identity] = ordinary.pop(identity)
    if "workers" in roles and (any(role in separated for role in DOCUMENT_ROLES)
                               or (folder, "workers") in observed.counts and "test_worker" in separated):
        separated["workers"] = ordinary
    for role in DOCUMENT_ROLES:
        legacy = f"astra-{role}"
        if legacy in roles and role not in roles:
            roles[roles.index(legacy)] = role
            names[role] = names.pop(legacy, ())
            models[role] = models.pop(legacy, Counter())
            model_names[role] = model_names.pop(legacy, {})
        if role in separated:
            separated[role] = (observed.counts.get((folder, legacy), {})
                               | observed.counts.get((folder, role), {}) | separated[role])
    for role in (*separate_roles, "workers"):
        if role not in separated:
            continue
        members = separated[role]
        states = Counter(members.values())
        busy, paused, exited = (states[state] for state in ("busy", "paused", "exited"))
        count = accounts.RoleSessionCounts(busy, len(members) - busy - paused - exited, paused, exited)
        if role in roles:
            counts[roles.index(role)] = count
        else:
            roles.append(role)
            counts.append(count)
        named: list[accounts.NamedSession] = []
        models[role] = Counter()
        model_names[role] = {}
        for identity, state in members.items():
            key = (folder, identity)
            model: accounts.SessionModel = observed.models.get(key) or accounts.SessionModelUnknown()
            if not isinstance(model, accounts.SessionModelUnknown):
                models[role][model] += 1
            name = observed.model_session_names.get(key)
            if not name and (job := observed.document_workers.get(identity)) is not None:
                name = job.name
            if name:
                named.append(accounts.NamedSession(name, state))
                model_names[role].setdefault(model, accounts.ModelSessionNames()).names.append(name)
        names[role] = tuple(named)
    if not separated and tuple(roles) == row.roles:
        return row
    return replace(row, roles=tuple(roles), role_counts=tuple(counts), named_sessions_by_role=names,
                   models_by_role=models, model_names_by_role=model_names)


def _board(reading: accounts.StatusReading, alerts: Mapping[str, QuotaAlert] | None,
           role_arrivals: Sequence[run_out.RoleArrival], context: RoleContextWindows | RoleCountsOnly, *,
           pilot_groups: Sequence[str] = (), move_targets: bool = False,
           account_settings: conf.ConfigRead | None = None, page_settings: conf.ConfigRead | None = None,
           colors: dict[str, str] | None = None) -> str:
    if account_settings is None:
        account_settings = conf.read("accounts")
    if page_settings is None:
        page_settings = conf.read("review_links")
    if colors is None:
        colors = account_colors.role_colors()
    thresholds = accounts.quota_tone_thresholds(page_settings)
    lines = accounts.status_board(reading, account_config=account_settings, include_empty_total=True, colors=colors,
                                  thresholds=thresholds)["rows"]
    rows_by_account: dict[str, list[accounts.BoardRow]] = {}
    labels: dict[str, accounts.BoardSpan] = {}
    groups: dict[str, list[tuple[str, accounts.BoardRow]]] = {}
    label = ""
    for line in lines[:-1]:
        cells = line["cells"]
        if cells["label"]:
            label = cells["label"][0]["text"]
            labels[label] = cells["label"][0]
        rows_by_account.setdefault(label, []).append(line)
        role = cells["roles"][0]["text"]
        if role and role != "spare":
            groups.setdefault(role, []).append((label, line))
    selected = {row.label: row.selected_roles for row in reading.rows}
    samples = role_activity.read(reading.checked_at)
    return (_accounts_table(reading, rows_by_account, labels, alerts or {}, colors, role_arrivals,
                            thresholds=thresholds, pilot_groups=pilot_groups, move_targets=move_targets,
                            account_settings=account_settings, page_settings=page_settings)
            + _roles_table(reading, groups, labels, selected, lines[-1], colors, samples, context))


def _model_cell(row: accounts.ModelsBoardRow, column: accounts.BoardColumn) -> str:
    key = column["key"]
    spans = row["cells"][key]
    attributes = ""
    if names := row["session_names"].get(key):
        cell_id = f'model-count-{row["model_name"]}-{row["effort"]}-{key}'
        attributes = _count_tooltip(cell_id, spans[0]["text"], names, "data-model-sessions")
    return f'<td class="{column["align"]}"{attributes}>{_spans(spans)}</td>'


def models_board(reading: accounts.StatusReading, *, colors: dict[str, str] | None = None) -> str:
    if colors is None:
        colors = account_colors.role_colors()
    table = accounts.models_board(reading, colors)
    jobs = tuple(role for role in DOCUMENT_ROLES if any(role in row.roles for row in reading.rows))
    columns = (*accounts.MODEL_COLUMNS[:-1],
               *(accounts.BoardColumn(key=job, heading=job, align="right") for job in jobs),
               accounts.MODEL_COLUMNS[-1])
    role_labels = {role: _spans([accounts.board_role_span(role, colors)]) for role in (*accounts.MODEL_ROLES, *jobs)}
    head = "".join(_sort_heading(column, "model", (*accounts.MODEL_COUNT_COLUMNS, *jobs),
                                label_markup=role_labels.get(column["key"], ""))
                   + ('<th class="left"></th>' if column["key"] == "model" else "")
                   for column in columns)
    rows = "".join(("<tr data-summary>" if index == len(table.rows) - 1 else "<tr>") + "".join(
        _model_cell(row, column)
        + (f'<td class="left">{_swatch(row["cells"]["model"])}</td>' if column["key"] == "model" else "")
        for column in columns) + "</tr>" for index, row in enumerate(table.rows))
    orders = html.escape(json.dumps(table.orders), quote=True)
    return (f'<section class="card models-card" data-sort-table="models" data-sort-orders="{orders}" '
            + 'data-detail-columns="0,1">'
            + f'<h2>Models</h2><div class="scroll"><table aria-label="Models"><thead><tr>{head}</tr></thead>'
            + f'<tbody>{rows}</tbody></table></div></section>')


def _step_markup(step: token_expiry.RenewalStep) -> str:
    prose = step.instruction if isinstance(step, token_expiry.CommandStep) else step
    markup = "".join(f"<code>{html.escape(part)}</code>" if index % 2 else html.escape(part)
                     for index, part in enumerate(prose.split("`")))
    if isinstance(step, token_expiry.CommandStep):
        markup += f'<code class="token-command" tabindex="0">{html.escape(step.command)}</code>'
    return markup


def _token_steps(token: token_expiry.TokenExpiry) -> str:
    heading = f"Renew {token.name}"
    content = "<ol>" + "".join(f"<li>{_step_markup(step)}</li>" for step in token.renewal_steps) + "</ol>"
    return (f'<details class="token-steps" data-token="{html.escape(token.key)}">'
            + f'<summary>{html.escape(heading)}</summary>{content}</details>')


def github_unlock_board(reading: accounts.StatusReading, *, notice_days: int) -> str:
    day = timedelta(days=1)
    lines: list[str] = []
    for observation in github_unlock.read_all(reading.checked_at, include_stale=True):
        if observation.checked_at is None:
            continue
        machine = html.escape(observation.machine)
        state = observation.state
        if isinstance(state, github_unlock.Warm):
            remaining = state.ends_at - reading.checked_at
            if remaining > notice_days * day:
                continue
            at = state.ends_at.astimezone(reading.zone)
            end = f'<time datetime="{state.ends_at.isoformat()}">{at:%a %m-%d %H:%M %Z}</time>'
            days = ceil(remaining / day)
            unit = "day" if days == 1 else "days"
            tone = "warning" if remaining <= day else "default"
            message = f"GitHub access ends {end}, in {days} {unit}."
        elif isinstance(state, github_unlock.Locked):
            tone = "error"
            message = ("git and gh cannot reach GitHub. Run <code>github-warmup</code> "
                       + f"at a terminal on {machine} to enter the passphrase.")
        else:
            continue
        if observation.late:
            minutes = (reading.checked_at - observation.checked_at) // timedelta(minutes=1)
            age = f"{minutes // 60} h" if minutes >= 60 else f"{minutes} min"
            tone = "muted"
            message = f"not known. The last check was {age} ago."
        lines.append(f'<p class="{tone}">{machine}: {message}</p>')
    if not lines:
        return ""
    return f'<section class="card github-unlock-card"><h2>GitHub access</h2>{"".join(lines)}</section>'


def tokens_board(reading: accounts.StatusReading) -> str:
    now, zone = reading.checked_at, reading.zone
    settings = conf.read("showrunners")
    try:
        leads = token_expiry.expiry_days(settings.values("token_expiry.lead_days").get("token_expiry.lead_days", ""))
    except (OSError, ValueError):
        leads = ()

    keys = settings.settings if isinstance(settings.settings, dict) else ()
    tokens = token_expiry.configured_tokens(keys, settings.values)
    rows: list[str] = []
    for token in tokens:
        alerts: list[str] = []
        end_date, days = token.end_date(), token.days_left(now, zone)
        end = f'<time datetime="{end_date}">{end_date}</time>' if end_date is not None else "Unknown"
        if token.expired(now, zone):
            alerts.append('<span class="error">Expired</span>')
        elif end_date is None:
            alerts.append("End date unavailable")
        elif not leads:
            alerts.append("Expiry schedule unavailable")
        elif token.expiry_lead(now, zone, leads) is not None:
            alerts.append('<span class="warning">Renew soon</span>')
        cells = (_cell(html.escape(token.name)), _cell(html.escape(token.purpose)), _cell(end),
                 _cell("Unknown" if days is None else str(max(days, 0)), "right"),
                 _cell("<br>".join(alerts) if alerts else "No active alert"))
        rows.append("<tr>" + "".join(cells) + "</tr>")
    head = "".join(f'<th class="{align}" scope="col">{heading}</th>' for heading, align in (
        ("token", "left"), ("purpose", "left"), ("ends", "left"), ("days left", "right"), ("state", "left")))
    steps = "".join(_token_steps(token) for token in tokens)
    return ('<section class="card tokens-card"><h2>Tokens</h2><div class="scroll">'
            f'<table aria-label="Tokens"><thead><tr>{head}</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>{steps}</section>')


def _move_time(at: datetime, zone: tzinfo) -> str:
    return html.escape(at.astimezone(zone).strftime("%a %H:%M %Z"))


def _move_cause(move: moves.MoveProgress) -> str:
    origin = move.initiator
    if origin is moves.MoveInitiator.AUTOMATIC:
        reason = move.reason.replace(" refused: ", " reached its ", 1)
        if reason.endswith(" reached its unknown limit"):
            reason = reason.removesuffix(" its unknown limit") + " a limit"
        return "automatic" + (f" · {html.escape(reason)}" if reason else "")
    source = f"{origin.name} session" if isinstance(origin, moves.HandMoveSession) else origin.value
    return f"by hand · {html.escape(source)}"


def join_move_retries(history: Sequence[moves.MoveProgress]) -> tuple[moves.MoveProgress, ...]:
    """Show the newest attempt for each member in the original batch."""
    records = {move.batch_id: move for move in history}
    batches = records.copy()
    if not any(move.retry_of for move in history):
        return tuple(history)
    for retry in sorted((move for move in history if move.retry_of), key=lambda move: move.started):
        parent = batches.get(retry.retry_of)
        if (parent is None or parent is retry or parent.retry_of or parent.machine != retry.machine
                or retry.initiator is not moves.MoveInitiator.CONSOLE or len(retry.members) != 1):
            continue
        attempt, = retry.members
        old = next((row for row in parent.members if row.member.reference == attempt.member.reference), None)
        if (old is None or old.kind is moves.MoveMemberKind.REQUEST
                or attempt.kind is moves.MoveMemberKind.REQUEST or not isinstance(retry.target, str)
                or (not isinstance(old.state, moves.MoveQueued) and old.state.target != retry.target)):
            continue
        original = records[parent.batch_id]
        member = replace(attempt, member=old.member, retry_batch=retry.batch_id)
        rows = tuple(member if row is old else row for row in parent.members)
        writers = [records[row.retry_batch] if row.retry_batch else original for row in rows]
        members = tuple(replace(row, writer_ended=writer.ended_at is not None or writer.writer_dead)
                        for row, writer in zip(rows, writers))
        ended = all(row.writer_ended for row in members)
        batches[parent.batch_id] = replace(parent, members=members,
            ended_at=max(map(_move_ended_at, writers)) if ended else None,
            writer_dead=ended and any(writer.writer_dead for writer in writers),
            stop_allowed=original.stop_allowed and original.active)
        del batches[retry.batch_id]
    # Keep the position of the most recent attempt.
    visible: dict[str, moves.MoveProgress] = {}
    for move in history:
        key = move.batch_id if move.batch_id in batches else move.retry_of
        if key in batches:
            visible[key] = batches[key]
    return tuple(visible.values())


def _selection_move(batches: list[moves.MoveProgress]) -> moves.MoveProgress:
    if len(batches) == 1:
        return batches[0]
    batches.sort(key=lambda batch: batch.started)
    first = batches[0]
    observations: list[tuple[datetime, moves.MoveProgress, moves.MoveMemberProgress]] = []
    for batch in batches:
        for row in batch.members:
            state = row.state
            if isinstance(state, moves.MoveQueued):
                at = batch.started
            elif isinstance(state, (moves.MemberWaiting, moves.MemberMoving)):
                at = state.started
            else:
                at = state.ended
            observations.append((at, batch, row))

    rows: dict[str, moves.MoveMemberProgress] = {}
    sources: dict[str, str] = {}
    for _, batch, row in sorted(observations, key=lambda item: item[0]):
        key = row.member.reference
        previous = rows.get(key)
        if row.writer_ended is None:
            row = replace(row, writer_ended=batch.ended_at is not None or batch.writer_dead)
        # An observation on the same account does not start the session again.
        if (isinstance(row.state, moves.MemberAlreadyOnTarget) and previous is not None
                and isinstance(previous.state, (moves.MemberMoved, moves.MemberAlreadyOnTarget))
                and previous.state.target == row.state.target):
            row = replace(row, resume_message=previous.resume_message, writer_ended=previous.writer_ended)
        sources[key] = batch.batch_id
        rows[key] = row
    live = any(batch.active for batch in batches)
    return moves.MoveProgress(
        first.batch_id, first.group, first.target, first.reason, first.initiator, first.started, tuple(rows.values()),
        cause=first.cause, selection_id=first.selection_id, machine=first.machine,
        card_selection=moves.MoveCardSelection(live, sources),
        ended_at=None if live else max(map(_move_ended_at, batches)),
        stopped=next((batch.stopped for batch in reversed(batches) if batch.stopped is not None), None),
        stop_allowed=any(batch.stop_allowed and batch.active for batch in batches),
        stop_requested=any(batch.stop_requested for batch in batches))


def move_cards(history: Sequence[moves.MoveProgress]) -> tuple[moves.MoveProgress, ...]:
    """Keep the position of the newest batch and the identity of the first batch."""
    groups: dict[str | int, list[moves.MoveProgress]] = {}
    for index, move in enumerate(history):
        groups.setdefault(move.selection_id or index, []).append(move)
    return tuple(_selection_move(group) for group in groups.values())


def checked_move_history(history: Sequence[moves.MoveProgress], reading: accounts.StatusReading
                          ) -> tuple[tuple[moves.MoveProgress, ...], set[tuple[str, str]]]:
    history = join_move_retries(history)
    local: list[moves.MoveProgress] = []
    remote: dict[str, list[moves.MoveProgress]] = {}
    routes = moves.recorded_move_routes({move.machine for move in history})
    for move in history:
        route = routes.get(move.machine)
        if isinstance(route, moves.LocalMoveRoute):
            local.append(move)
        elif route is not None:
            remote.setdefault(route.alias, []).append(move)
    live = reading.live_claude_accounts.union((observed["session"], account.label)
        for account in reading.rows for observed in account.sessions if observed["state"] in ("busy", "idle"))
    checks = moves.local_move_retry_observations(local, live, {move.batch_id for move in local})
    for records in remote.values():
        checks.update(moves.recorded_move_retry_observations(records))
    retryable = {key for key, observation in checks.items() if isinstance(observation.check, moves.MoveRetryAllowed)}

    def checked_member(batch: str, row: moves.MoveMemberProgress) -> moves.MoveMemberProgress:
        state = row.state
        observation = checks.get((batch, row.member.reference))
        if not isinstance(state, moves.MemberMoveFailed) or observation is None:
            return row
        # A session read can precede the successful retry in the same refresh.
        confirmed = max(state.ended, observation.succeeded_at or state.ended)
        running = observation.running_account if reading.checked_at >= confirmed else None
        if running is not None and running != state.target:
            return replace(row, state=moves.MemberRetainedOnAccount(
                state.ended, state.elapsed, state.reason, state.target, failure_kind=state.failure_kind, account=running))
        if running is not None or observation.check is moves.MoveRetryRefusal.LATER_SUCCESS:
            return replace(row, state=moves.MemberMoved(
                confirmed, state.elapsed, target=state.target,
                later=observation.check is moves.MoveRetryRefusal.LATER_SUCCESS,
                kept_stopped=observation.kept_stopped and running is None))
        return row

    return tuple(replace(move, members=tuple(checked_member(move.batch_id, row) for row in move.members))
                 for move in history), retryable


def move_failure_text(kind: moves.MoveFailureKind, member_name: str = "", *,
                      source: Literal["retry request", "move row"] = "retry request") -> str:
    """Give the text for a move row or a failed retry request."""
    retry = source == "retry request"
    match kind:
        case moves.MoveFailureKind.MOVE_IN_PROGRESS:
            return "Another move is in progress." + (" Try again when it ends." if retry else "")
        case moves.MoveFailureKind.NO_SAVED_SESSION:
            return f"{member_name} has no saved session."
        case moves.MoveFailureKind.ROW_HELD:
            return "Another task held its row." + (" Try again when it ends." if retry else "")
        case moves.MoveFailureKind.MOVE_ENDED:
            return "The move ended before it reached this row." + (" Try again." if retry else "")
        case moves.MoveFailureKind.USER_STOP:
            return moves.USER_STOP_REASON + "."
        case moves.MoveFailureKind.WORKER_PAUSED:
            return "The worker is paused."
        case moves.MoveFailureKind.PROGRAM_CHANGE_OPEN:
            return "Its change between Claude and Codex did not finish."
        case moves.MoveFailureKind.NO_USAGE:
            return "The account has no usage left."
        case moves.MoveFailureKind.OTHER:
            return "The retry did not start. Try again." if retry else ""


def _move_refusal(move: moves.MoveProgress, failure: moves.MemberMoveFailed) -> str:
    target = failure.target
    destination = f" to {html.escape(target)}" if isinstance(target, str) else ""
    detail = move_failure_text(failure.failure_kind, move.group, source="move row")
    text = f" {html.escape(detail)}" if detail else ""
    return f'<p class="mv-line"><span class="error">{html.escape(move.group)} did not move{destination}.</span>{text}</p>'


def _stopped_move_card(move: moves.MoveProgress, stop: moves.StoppedGroupMove) -> str:
    moved = move.moved_count
    source = html.escape(stop.source)
    destination = html.escape(move.target) if isinstance(move.target, str) else "the destination"
    group = html.escape(move.group)
    lines: list[str] = []
    recovery = 0
    accounts_left: dict[str, int] = {}
    for row in move.members:
        if row.kind is moves.MoveMemberKind.REQUEST or not isinstance(row.state, moves.MemberMoveFailed):
            continue
        if row.state.stopped:
            recovery += 1
        elif (isinstance(row.state, moves.MemberRetainedOnAccount) or row.state.failure_kind is moves.MoveFailureKind.USER_STOP
              ) and (account := row.account_if_skipped(stop.source)):
            accounts_left[account] = accounts_left.get(account, 0) + 1
    stays = [(f"One of the {group} that did not move stays on {html.escape(account)}." if count == 1 else
              f"The {count} {group} that did not move stay on {html.escape(account)}.")
             for account, count in sorted(accounts_left.items())]
    restored_account = stop.source if stop.restored_account is None else stop.restored_account
    if restored_account and stop.restored:
        stays.append(f"New {group} start on {html.escape(restored_account)} again.")
    if stays:
        lines.append(f'<p class="mv-line">{" ".join(stays)}</p>')
    if recovery:
        verb = "needs" if recovery == 1 else "need"
        lines.append(f'<p class="mv-line">{recovery} {verb} recovery.</p>')
    if moved:
        batch = html.escape(move.batch_id, quote=True)
        subject = "it" if moved == 1 else f"the {moved}"
        back = (f' <button type="button" class="mv-action" data-move-back="{batch}">'
                + f'Move {subject} back to {source}</button>' if isinstance(moves.move_destination(stop.source), str) else "")
        name = group.removesuffix("s") if moved == 1 else group
        verb = "is" if moved == 1 else "are"
        lines.append(f'<p class="mv-line">The {moved} {name} that moved {verb} on {destination}.{back}</p>')
    return "".join(lines)


_MOVING_STAGES = ("waiting", "stopping", "starting")
_MOVE_COUNT_ORDER = (*_MOVING_STAGES, "running", "elsewhere", "failed", "not moved")


def _member_stage(state: moves.MoveMemberState, destination: moves.MoveDestination, active: bool) -> str:
    match state:
        case moves.MemberMoved(target=target) | moves.MemberAlreadyOnTarget(target=target):
            if isinstance(target, str) and isinstance(destination, str) and target != destination:
                return "elsewhere"
            return "kept stopped" if state.kept_stopped else "running"
        case moves.MemberRetainedOnAccount():
            return "elsewhere"
        case moves.MemberMoving(stopped=True):
            return "starting"
        case moves.MemberMoving():
            return "stopping"
        case moves.MoveQueued() | moves.MemberWaiting():
            return "waiting"
        case moves.MemberMoveFailed():
            return "failed" if state.stopped and not active else "not moved"


def _move_counts(move: moves.MoveProgress, *, show_names: bool = False) -> tuple[Counter[str], dict[str, list[str]]]:
    active = move.active
    names: dict[str, list[str]] = {stage: [] for stage in _MOVING_STAGES} if active and show_names else {}
    counts: Counter[str] = Counter()
    for row in move.members:
        if row.kind is moves.MoveMemberKind.REQUEST:
            continue
        stage = _member_stage(row.state, move.target, active)
        counts[stage] += 1
        if stage in names:
            names[stage].append(row.member.name.rsplit("/", 1)[-1])
    return counts, names


def _move_names(names: dict[str, list[str]]) -> str:
    lines: list[str] = []
    for stage, members in names.items():
        if members:
            items = "".join(f'<span class="mv-name">{html.escape(name)}</span>' for name in sorted(members, key=str.casefold))
            lines.append(f'<p class="mv-names"><span data-move-stage="{stage}">{stage}</span>{items}</p>')
    return "".join(lines)


def _move_count_text(counts: Counter[str]) -> str:
    return "".join(f'<span class="mv-count"><b data-move-stage="{stage}">{counts[stage]}</b> {stage}</span>'
                   for stage in _MOVE_COUNT_ORDER if counts[stage])


def _move_bar(counts: Counter[str]) -> str:
    # A worker that the move kept stopped has no part in the bar.
    total = sum(counts[stage] for stage in _MOVE_COUNT_ORDER)
    if not total:
        return ""
    label = ", ".join(f"{counts[stage]} {stage}" for stage in _MOVE_COUNT_ORDER if counts[stage])
    bar = "".join(f'<span data-move-stage="{stage}" style="width:{counts[stage] / total:.3%}"></span>'
                  for stage in _MOVE_COUNT_ORDER if counts[stage])
    return f'<div class="mv-bar" role="img" aria-label="{label}">{bar}</div>'


def _move_wait_text(waiting: moves.MemberWaiting) -> str:
    return f"Waits for {html.escape(waiting.holder)} to end."


def _move_target(move: moves.MoveProgress) -> str:
    target = move.target if isinstance(move.target, str) else "destination unavailable"
    return html.escape(f"{move.group} → {target}")


def _move_stage(move: moves.MoveProgress, zone: tzinfo) -> str:
    if not move.active:
        stopped = f"{moves.USER_STOP_REASON} · " if move.stopped is not None else ""
        return f"{stopped}Ended {_move_time(_move_ended_at(move), zone)}"
    for row in move.members:
        if row.kind is moves.MoveMemberKind.REQUEST and isinstance(row.state, moves.MemberWaiting):
            return _move_wait_text(row.state)
    return "Moving"


def _move_attention(move: moves.MoveProgress, zone: tzinfo, retryable: Collection[tuple[str, str]]) -> str:
    rows: list[str] = []
    active = move.active
    ended = move.ended_at is not None or move.writer_dead
    for row in move.members:
        state = row.state
        member = row.member
        if row.kind is moves.MoveMemberKind.REQUEST:
            if isinstance(state, moves.MemberMoveFailed):
                return _move_refusal(move, state)
            continue
        action = ""
        if isinstance(state, (moves.MemberMoved, moves.MemberAlreadyOnTarget)) and (
            row.resume_message is moves.MoveResumeMessage.UNCONFIRMED
            or (row.resume_message is moves.MoveResumeMessage.PENDING and (ended if row.writer_ended is None else row.writer_ended))
        ):
            account = f" on {html.escape(state.target)}" if isinstance(state.target, str) else ""
            status = f'<strong>Moved and running{account}.</strong> Resume message delivery is unknown.'
        elif isinstance(state, moves.MemberMoveFailed):
            detail = move_failure_text(state.failure_kind, member.name, source="move row")
            if state.failure_kind is moves.MoveFailureKind.ROW_HELD and row.waited_for:
                detail = f"{row.waited_for[0].upper()}{row.waited_for[1:]} held its row."
            if isinstance(state, moves.MemberRetainedOnAccount):
                status = f'<strong>Not moved.</strong> Runs on {html.escape(state.account)}.'
            elif state.stopped:
                if state.failure_kind is moves.MoveFailureKind.MOVE_ENDED:
                    detail = "The move ended after it stopped this session."
                detail = detail or "The session did not become ready."
                tone = "" if active else ' class="error"'
                status = f'<strong{tone}>Did not start.</strong> {html.escape(detail)}'
            elif (state.failure_kind is moves.MoveFailureKind.USER_STOP and move.stopped is not None
                  and (source := row.account_if_skipped(move.stopped.source))):
                status = f'<strong>Not moved.</strong> Runs on {html.escape(source)}.'
            else:
                status = '<strong>Not moved.</strong>' + (f" {html.escape(detail)}" if detail else "")
            source = (move.card_selection.member_batches[member.reference]
                      if move.card_selection is not None else move.batch_id)
            if (source, member.reference) in retryable:
                action = (f'<button type="button" class="mv-action" data-retry-move="{html.escape(source, quote=True)}"'
                          f' data-move-member="{html.escape(member.reference, quote=True)}">'
                          f'Move {html.escape(member.name)} again</button>')
        else:
            continue
        at = state.ended.astimezone(zone).strftime("%H:%M:%S")
        rows.append("<tr>" + _cell(html.escape(member.name)) + _cell(status) + _cell(at) + _cell(action, "right") + "</tr>")
    if not rows:
        return ""
    count = len(rows)
    group = html.escape(move.group)
    singular = group.removesuffix("s")
    needs = f"1 {singular} needs" if count == 1 else f"{count} {group} need"
    batch = html.escape(move.batch_id, quote=True)
    return (f'<details class="mv-attention" data-move-details="{batch}" open><summary>{needs} attention</summary>'
            f'<div class="scroll"><table aria-label="{group.capitalize()} that need attention"><thead><tr>'
            f'<th scope="col" class="left">{singular}</th><th scope="col" class="left">status</th>'
            '<th scope="col" class="left">time</th><th scope="col" aria-label="action"></th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div></details>')


def _move_duration(seconds: float) -> str:
    return f"{ceil(seconds / 60)} min" if seconds > 90 else f"{ceil(seconds)} s"


def _move_start_seconds(move: moves.MoveProgress, history: Sequence[moves.MoveProgress]) -> float:
    retries = {row.retry_batch for row in move.members if row.retry_batch}
    cutoff = max((past.started for past in history if past.batch_id in retries), default=move.started)
    durations = [row.state.elapsed.total_seconds() for past in history
                 if past.group == move.group and past.machine == move.machine
                 for row in past.members if isinstance(row.state, moves.MemberMoved)
                 and not row.state.later and not row.state.kept_stopped
                 and row.state.elapsed > timedelta() and row.state.ended <= cutoff]
    if durations:
        return max(durations)
    return _move_default_seconds()


def _move_default_seconds() -> int:
    account_config = conf.read_or_repository("accounts", missing_keys_from_repository=True)
    return account_config.whole("move.start_default_seconds")


def _group_move_budget_seconds(move: moves.MoveProgress, history: Sequence[moves.MoveProgress]) -> float:
    """Use the full duration of the last complete selection, or the configured default."""
    selection = move.selection_id or move.batch_id
    previous = [past for past in history
                if past.group == move.group and past.machine == move.machine and past.cause == move.cause
                and (past.selection_id or past.batch_id) != selection and not past.retry_of
                and past.scope is moves.MoveScope.GROUP
                and not past.writer_dead and past.stopped is None and not past.active
                and past.ended_at is not None and past.ended_at <= move.started
                and not any(row.retry_batch for row in past.members)]
    if not previous:
        return _move_default_seconds()
    latest = max(previous, key=_move_ended_at)
    key = latest.selection_id or latest.batch_id
    batches = [past for past in previous if (past.selection_id or past.batch_id) == key]
    started = min(batch.started for batch in batches)
    ends = (row.state.ended for batch in batches for row in batch.members
            if row.kind is not moves.MoveMemberKind.REQUEST
            and (isinstance(row.state, moves.MemberAlreadyOnTarget)
                 or isinstance(row.state, moves.MemberMoved) and not row.state.later))
    duration = (max(ends, default=started) - started).total_seconds()
    return duration if duration > 0 else _move_default_seconds()


def _move_time_left(move: moves.MoveProgress, usual: float, now: datetime,
                    history: Sequence[moves.MoveProgress], counts: Counter[str]) -> str:
    if any(isinstance(row.state, moves.MemberWaiting) for row in move.members):
        return ""
    total = counts.total()
    unfinished = counts["waiting"] + counts["stopping"] + counts["starting"]
    if not unfinished:
        return ""
    if total > 1 and not move.retry_of and not any(row.retry_batch for row in move.members):
        budget = _group_move_budget_seconds(move, history)
        age = (now - move.started).total_seconds()
        seconds = ceil(min(unfinished * budget / total, budget - age))
        if seconds <= 0:
            return "Taking longer than expected"
        duration = f"{seconds // 60} min {seconds % 60} s" if seconds > 90 else f"{seconds} s"
        return f"about {duration} left"
    remaining = 0.0
    for row in move.members:
        state = row.state
        if row.kind is moves.MoveMemberKind.REQUEST:
            continue
        if isinstance(state, moves.MoveQueued):
            remaining = max(remaining, usual)
        elif isinstance(state, moves.MemberMoving):
            elapsed = max(0.0, (now - state.started).total_seconds())
            remaining = max(remaining, usual - elapsed)
    return f"about {_move_duration(remaining)} left" if remaining else ""


def _move_member_lines(move: moves.MoveProgress, usual: float, now: datetime | None) -> str:
    lines: list[str] = []
    for row in move.members:
        if row.kind is moves.MoveMemberKind.REQUEST:
            continue
        state = row.state
        if isinstance(state, moves.MemberWaiting):
            text = f"waits for {html.escape(state.holder)} to end."
            if usual:
                text += f" The start then takes about {_move_duration(usual)}."
        elif isinstance(state, moves.MemberMoving) and now is not None and (now - state.started).total_seconds() > usual:
            extra = (now - state.started).total_seconds() - usual
            text = f"takes {_move_duration(extra)} longer than usual."
        elif isinstance(state, (moves.MemberMoved, moves.MemberAlreadyOnTarget)) and (
                row.waited_for or row.retry_batch or _member_stage(state, move.target, move.active) == "kept stopped"):
            text = "moved."
        else:
            continue
        lines.append(f'<p class="mv-line">{html.escape(row.member.name)} {text}</p>')
    return "".join(lines)


def _move_current(move: moves.MoveProgress, zone: tzinfo, retryable: Collection[tuple[str, str]],
                  history: Sequence[moves.MoveProgress] = (), now: datetime | None = None, *,
                  countdown: str = "") -> str:
    counts, names = _move_counts(move, show_names=True)
    usual = 0.0
    time_left = ""
    if now is not None and move.active:
        usual = _move_start_seconds(move, history)
        time_left = _move_time_left(move, usual, now, history, counts)
    total = counts.total()
    group_name = move.group.removesuffix("s") if total == 1 else move.group
    units = f"{total} {group_name} · " if total else ""
    batch = html.escape(move.batch_id, quote=True)
    head = (f'<p class="mv-head" data-move-batch="{batch}"><strong>{_move_target(move)}</strong>'
            f'<small>{html.escape(units)}{_move_cause(move)} · Started {_move_time(move.started, zone)}</small></p>')
    action = ""
    if move.active and move.stop_allowed and moves.claude_move_group(move.group) is not None:
        if move.stop_requested:
            action = '<span class="mv-stop">Stop requested</span>'
        else:
            group = html.escape(move.group, quote=True)
            action = f'<button type="button" class="mv-action mv-stop" data-stop-move="{group}">Stop move</button>'
    estimate = f'<small>{time_left}</small>' if time_left else ""
    status = f'<p class="mv-status"><strong>{_move_stage(move, zone)}</strong>{_move_count_text(counts)}{estimate}{action}{countdown}</p>'
    stopped = _stopped_move_card(move, move.stopped) if move.stopped is not None else ""
    return (head + status + _move_bar(counts) + _move_names(names) + _move_member_lines(move, usual, now)
            + _move_attention(move, zone, retryable) + stopped)


def _move_history(history: Sequence[moves.MoveProgress], zone: tzinfo,
                  retryable: Collection[tuple[str, str]]) -> str:
    running_rows: list[str] = []
    earlier_rows: list[str] = []
    for move in history:
        batch = html.escape(move.batch_id, quote=True)
        counts, _ = _move_counts(move)
        active = move.active
        result = _move_count_text(counts) + "".join(
            f'<p class="mv-line mv-kept-stopped">{html.escape(row.member.name)} moved.</p>' for row in move.members
            if _member_stage(row.state, move.target, active) == "kept stopped")
        if active:
            if not result:
                result = _move_stage(move, zone)
            result = (f'<div class="mv-dialog-result"><div class="mv-row-progress">{_move_bar(counts)}{result}</div>'
                      f'<button type="button" class="mv-action" data-show-move-progress="{batch}">Show</button></div>')
        else:
            result += _move_attention(move, zone, retryable)
            if move.stopped is not None:
                result += f'<p class="mv-line">{moves.USER_STOP_REASON}</p>' + _stopped_move_card(move, move.stopped)
        started = _move_time(move.started, zone)
        row_marker = clear = ""
        end = "" if active else _move_time(_move_ended_at(move), zone)
        if not active:
            row_marker = f' data-move-row="{batch}"'
            clear = _clear_button(batch, started)
        row = (f'<tr{row_marker}>' + _cell(started) + _cell(_move_target(move))
               + _cell(_move_cause(move)) + _cell(result) + _cell(end, "right") + _cell(clear, "right") + "</tr>")
        (running_rows if active else earlier_rows).append(row)
    title = "Moves" if running_rows else "Earlier moves"
    return _history_table(title, ("started", "move", "cause", "result"), ("ended", ""), running_rows, earlier_rows, "all")


def _clear_button(identity: str, stamp: str) -> str:
    return (f'<button type="button" class="mv-clear" data-clear-move="{identity}"'
            f' aria-label="Clear the move of {stamp}">Clear</button>')


def _history_table(title: str, left: tuple[str, ...], right: tuple[str, ...],
                   running_rows: list[str], earlier_rows: list[str], clear_id: str) -> str:
    if not running_rows and not earlier_rows:
        return '<p class="next-muted">No earlier moves.</p>'
    clear_all = (f'<div class="mv-clear-all"><button type="button" class="mv-clear" data-clear-move="{clear_id}">Clear all</button></div>'
                 if earlier_rows else "")
    running_body = f'<tbody aria-label="Running moves">{"".join(running_rows)}</tbody>' if running_rows else ""
    earlier_body = f'<tbody aria-label="Earlier moves">{"".join(earlier_rows)}</tbody>' if earlier_rows else ""
    headings = "".join(f'<th class="{align}">{name}</th>' for align, names in (("left", left), ("right", right)) for name in names)
    return (clear_all + f'<div class="scroll"><table aria-label="{title}"><thead><tr>{headings}</tr></thead>'
            + running_body + earlier_body + "</table></div>")


@dataclass(frozen=True)
class RoleMove:
    log_id: str
    ended_ns: int | None
    name: str
    before: moves.PreviewProfile
    after: moves.PreviewProfile
    account: str
    state: Literal["pending", "unconfirmed", "failed", "saved", "proved"]
    reason: str
    title: str = ""


def role_move_history(entries: Sequence[RoleMove], zone: tzinfo, labels: dict[str, str]) -> str:
    def profile(value: moves.PreviewProfile) -> str:
        family, model = value["family"], value["model"]
        if family == "claude":
            model = next((key.split(":")[1] for key, name in labels.items()
                          if key.startswith("claude:") and name == model), model)
        else:
            model = labels.get(f"{family}:{model}", model)
        return " · ".join(filter(None, (family.capitalize(), model, value["effort"])))

    states = {
        "pending": ("warning", "Pending"),
        "unconfirmed": ("warning", "Not confirmed."),
        "failed": ("error", "Not moved."),
        "saved": ("success", "Saved"),
        "proved": ("success", "Moved"),
    }
    running: list[str] = []
    finished: list[str] = []
    clear_id = ""
    for entry in sorted(reversed(entries), key=lambda item: item.ended_ns or 0, reverse=True):
        end = marker = clear = ""
        tone, text = states[entry.state]
        result = f'<strong class="{tone}">{text}</strong>'
        if entry.ended_ns is not None:
            if not finished:
                clear_id = f"role:all:{entry.ended_ns}"
            end = _move_time(datetime.fromtimestamp(entry.ended_ns // 10**9, timezone.utc), zone)
            identity = f"role:{entry.log_id}"
            marker = f' data-move-row="{identity}"'
            clear = _clear_button(identity, end)
        if entry.reason:
            result += " " + html.escape(entry.reason)
        marker += f' data-move-state="{entry.state}"'
        if entry.title:
            marker += f' title="{html.escape(entry.title)}"'
        values = (entry.name, profile(entry.before), profile(entry.after), entry.account)
        row = (f'<tr{marker}>' + _cell(end) + "".join(_cell(html.escape(value)) for value in values)
               + _cell(result) + _cell(clear, "right") + "</tr>")
        (finished if entry.ended_ns is not None else running).append(row)
    return _history_table("Role moves", ("ended", "session", "from", "to", "account", "result"), ("",),
                          running, finished, clear_id)


def role_moves_dialog() -> str:
    body = (page_frame.action_failure("role-moves-clear-failure")
            + page_frame.action_failure("role-moves-read-failure")
            + '<div class="mv-card" data-role-history><div data-earlier-moves>Reading role moves…</div></div>')
    return page_frame.console_dialog(ROLE_MOVES_DIALOG, "accounts-role-moves-title", "Role moves", body)


def _move_ended_at(move: moves.MoveProgress) -> datetime:
    """Use the stop time, batch end, last member result or start time, in that order."""
    if move.card_selection is not None and move.ended_at is not None:
        return move.ended_at
    if move.stopped is not None:
        return move.stopped.ended
    if move.ended_at is not None:
        return move.ended_at
    return max((row.state.ended for row in move.members
                if isinstance(row.state, (moves.MemberMoved, moves.MemberAlreadyOnTarget, moves.MemberMoveFailed))),
               default=move.started)


def moves_board(history: Sequence[moves.MoveProgress], now: datetime, zone: tzinfo,
                retryable: Collection[tuple[str, str]] = (), *,
                shown_after_end: timedelta | Literal["configured"] = "configured",
                saved: Sequence[moves.MoveProgress] | None = None) -> str:
    """Show each move until its own countdown ends."""
    samples = history if saved is None else saved
    history = move_cards(history)
    if shown_after_end == "configured":
        shown_after_end = timedelta(minutes=conf.read("review_links").whole(MOVES_SHOWN_AFTER_END_KEY))
    running = sorted((move for move in history if move.active), key=lambda move: move.started, reverse=True)
    current = ['<div class="mv-current" data-move-active>' + _move_current(move, zone, retryable, samples, now)
               + "</div>" for move in running]
    if shown_after_end > timedelta():
        finished = sorted((move for move in history if not move.active), key=_move_ended_at, reverse=True)
        for move in finished:
            expires = _move_ended_at(move) + shown_after_end
            seconds = ceil((expires - now).total_seconds())
            if seconds <= 0:
                break
            countdown = (f'<small class="mv-away" aria-live="off" data-move-expires="{expires.timestamp()}">'
                         + f'goes away in <b>{seconds // 60}:{seconds % 60:02d}</b></small>')
            current.append('<div class="mv-current">' + _move_current(move, zone, retryable, samples, now,
                                                                        countdown=countdown) + "</div>")
    if not current:
        return ""
    return ('<section class="card mv-card" aria-label="Moves">'
            + '<header class="lg-heading"><h2>Moves</h2><button type="button" class="console-close"'
            + ' data-close-move-progress aria-label="Close" title="Close">×</button></header>'
            + "".join(current) + "</section>")


MOVES_SHOWN_AFTER_END_KEY = "accounts_moves_shown_after_end_minutes"
MOVE_REFRESH_KEY = "accounts_move_refresh_seconds"


def page_actions() -> tuple[str, ...]:
    """The page action buttons of the Accounts page heading."""
    return (page_frame.page_action_button("accounts-moves", "arrow-right-left", "Moves", MOVES_DIALOG),
            page_frame.page_action_button("accounts-role-moves", "user-cog", "Role moves", ROLE_MOVES_DIALOG),
            page_frame.page_action_button("accounts-faults", "bug", "Active faults", FAULTS_DIALOG))


def _fault_time(at: datetime, now: datetime, zone: tzinfo) -> str:
    local = at.astimezone(zone)
    return f"{local:%H:%M}" if local.date() == now.astimezone(zone).date() else f"{local:%a %H:%M}"


def _fault_alert(fault: account_faults.ActiveFault, now: datetime, zone: tzinfo) -> str:
    if fault.last_alert is not None:
        return f"alert sent {_fault_time(fault.last_alert, now, zone)}"
    if now >= fault.alert_at:
        return '<span class="next-muted">Alert pending</span>'
    return f'<span class="next-muted">Alert at {_fault_time(fault.alert_at, now, zone)} if it stays</span>'


def faults_dialog(faults: Sequence[account_faults.ActiveFault], now: datetime, zone: tzinfo, hold: timedelta) -> str:
    """Show each active fault and when its alert was sent."""
    minutes = round(hold.total_seconds() / 60)
    hold_note = f"A fault that stays {minutes} minutes is due for an alert."
    try:
        holder = staff.duty_holder(staff.snapshot(), staff.Duty.ACCOUNT_FAULTS)
    except (OSError, ValueError, staff.StaffRefused):
        alert_note = hold_note + " The account-faults duty holder is unavailable."
    else:
        alert_note = (f"A fault that stays {minutes} minutes sends an alert to {html.escape(holder.name)}."
                      if isinstance(holder, staff.StaffRow) else hold_note + " No one holds the account-faults duty.")
    note = f'<p class="fault-note next-muted">{alert_note}</p>'
    if faults:
        head = "".join(f'<th class="{side}" scope="col">{name}</th>' for side, name in (
            ("left", "fault"), ("left", "machine"), ("left", "first"), ("left", "last"), ("right", "count"), ("left", "alert")))
        rows = "".join(
            "<tr>" + _cell(html.escape(fault.note)) + _cell(fault.machine) + _cell(_fault_time(fault.first, now, zone))
            + _cell(_fault_time(fault.last, now, zone)) + _cell(str(fault.count), "right")
            + _cell(_fault_alert(fault, now, zone)) + "</tr>" for fault in faults)
        body = ('<div class="scroll"><table aria-label="Active faults"><thead><tr>' + head + "</tr></thead><tbody>"
                + rows + "</tbody></table></div>")
    else:
        body = "<p>No active faults.</p>"
    return page_frame.console_dialog(FAULTS_DIALOG, "accounts-faults-title", "Active faults",
                                     f"<div data-faults>{body}{note}</div>")


def active_faults(reading: accounts.StatusReading) -> str:
    """Show the faults and alert times from the last read."""
    hold = account_faults.hold_time()
    return faults_dialog(account_faults.active(hold), reading.checked_at, reading.zone, hold)


def moves_dialog(history: Sequence[moves.MoveProgress], zone: tzinfo,
                 retryable: Collection[tuple[str, str]] = ()) -> str:
    """Show running moves first in the table. Show the latest stopped move above the table."""
    history = move_cards(history)
    latest = history[0] if history and history[0].stopped is not None and not history[0].active else None
    running = [move for move in history if move.active]
    earlier = [move for move in history if not move.active and move is not latest]
    current = ""
    if latest is not None:
        batch = html.escape(latest.batch_id, quote=True)
        current += (f'<div class="mv-current" data-move-row="{batch}">'
                    + _move_current(latest, zone, retryable)
                    + f'<p class="mv-clear-all"><button type="button" class="mv-clear" data-clear-move="{batch}">'
                    + 'Clear</button></p></div>')
    earlier_html = _move_history([*running, *earlier], zone, retryable) if running or earlier or not current else ""
    body = (page_frame.action_failure("moves-clear-failure")
            + f'<div class="mv-card" data-moves-history>{current}<div data-earlier-moves>{earlier_html}</div></div>')
    return page_frame.console_dialog(MOVES_DIALOG, "accounts-moves-title", "Moves", body)


def logins_board(reading: accounts.StatusReading, *, settings: conf.ConfigRead | None = None,
                 page_settings: conf.ConfigRead | None = None, colors: dict[str, str] | None = None) -> str:
    heading = '<section class="card lg-card"><h2>Logins</h2>'
    try:
        if settings is None:
            settings = conf.read("accounts")
        requests = login_sittings.login_requests(reading, settings)
        if not requests.current:
            return ""
        thresholds = login_sittings.LoginCardThresholds.read(settings)
        if page_settings is None:
            page_settings = conf.read("review_links")
        timeout_ms = ceil(page_settings.number("accounts_page_seconds") * 1000)
        heading = ('<section class="card lg-card"><div class="lg-heading"><h2>Logins</h2>'
                   f'<button type="button" data-read-logins data-login-read-timeout-ms="{timeout_ms}">'
                   'Read now</button></div>'
                   '<p class="lg-next error" data-login-read-error role="status" hidden></p>')
    except (OSError, ValueError):
        return heading + '<p class="lg-next next-muted">Login requests unavailable.</p></section>'
    if colors is None:
        colors = account_colors.role_colors()
    rows: list[str] = []
    for end in requests.current:
        account = _spans([accounts.account_label_span(end.account, colors)])
        at = end.at.astimezone(reading.zone)
        remaining = end.at - reading.checked_at
        tone = "error" if remaining < thresholds.error else "warning" if remaining < thresholds.warning else "default"
        when = f'<time datetime="{end.at.isoformat()}"><span class="{tone}">{at:%a %m-%d %H:%M %Z}</span></time>'
        action = f"/login in a {html.escape(end.account)} session"
        rows.append("<tr>" + _cell(account) + _cell(html.escape(end.machine)) + _cell(when) + _cell(action) + "</tr>")
    upcoming = ""
    if isinstance(requests.upcoming, login_sittings.ScheduledLoginRequest):
        next_end = min(requests.upcoming.batch.ends, key=lambda end: (end.at, end.account))
        at = requests.upcoming.at.astimezone(reading.zone)
        upcoming = (f'<p class="lg-next next-muted">Next request: {html.escape(next_end.account)}, '
                    f'{at:%a %m-%d}</p>')
    headers = "".join(f'<th class="left" scope="col">{name}</th>'
                      for name in ("account", "machine", "login ends", "action"))
    return (heading + '<div class="scroll"><table aria-label="Logins">'
            + f'<thead><tr>{headers}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
            + upcoming + "</section>")


def read_logins_now() -> Saved | Refused | SaveFailed:
    """Read login dates in a child process."""
    from scripts.review_links.console_tune import Refused, SaveFailed, Saved

    try:
        done = subprocess.run((*CHILD[:2], "scripts.accounts.login_sittings", "read-now"),
                              capture_output=True, timeout=conf.read("review_links").number("accounts_page_seconds"),
                              check=False)
    except (OSError, ValueError, subprocess.SubprocessError):
        return SaveFailed("The login dates could not be read.")
    if done.returncode == login_sittings.LoginReadExit.SAVED:
        return Saved()
    if done.returncode == login_sittings.LoginReadExit.BUSY:
        return Refused("A login date read is in progress.")
    if done.returncode == login_sittings.LoginReadExit.WRONG_HOST:
        return Refused("Read login dates on the reminder host.")
    return SaveFailed("The login dates could not be read.")


def _role_profiles(registry: str) -> str:
    snapshot = models_registry.ConfigurationSources(
        models_registry.registry_path(), registry, registry_rows.configuration_rows(registry))
    jobs: list[str] = []
    for role in DOCUMENT_ROLES:
        setting = models_registry.role_setting(snapshot, role, "", "model")
        if isinstance(setting, models_registry.RoleSettingValue):
            profile = models_registry.parse_role_profiles(setting.value)[0].value()
            section, key = registry_rows.role_write_address(registry_rows.parse_role_key(setting.key))
            source = f"{section}.{key}"
        else:
            profile = "Unavailable"
            source = "roles.design_reviewer" if role == "reviewer" else f"roles.{role}"
        jobs.append(f'<li data-job-profile="{role}"><strong>{role}</strong> '
                    + f'<span data-job-setting title="{html.escape(source, quote=True)}">{html.escape(profile)}</span>'
                    + f'<button type="button" data-move-profile-entry="change" data-move-profile-key="{role}" '
                    + 'aria-haspopup="dialog" aria-expanded="false" hidden>Move</button></li>')
    return ('<section class="card role-profiles" hidden><h2>Role profiles</h2>'
            + '<p class="error" data-profile-read-error role="alert" hidden></p>'
            + '<div data-pilot-profiles hidden></div>'
            + '<div data-next-job-profiles hidden><p>Next job</p><ul>' + "".join(jobs) + '</ul></div></section>'
            + '<section class="card" data-queued-profiles hidden><h2>Queued profile moves</h2>'
            + '<ul data-queued-profile-rows></ul><p data-queued-profile-error role="alert" hidden></p></section>')


def _pilot_next_groups(record: staff.StaffSnapshot, snapshot: models_registry.RegistryReadSnapshot) -> tuple[str, ...]:
    """Identify the Next controls that need pilot data before they open."""
    groups = Counter(group for _, group, _, _ in moves.PROFILE_ROLES if group)
    profile_snapshot = models_registry.ReadOnlyProfileSnapshot(
        snapshot.path, snapshot.text, registry_rows.configuration_rows(snapshot.text), frozen_catalog=True)

    def pilot_group(kind: development_roles.BaseKind) -> bool:
        members = staff.active(record, development_roles.staff_kind(kind, test=True))
        return (bool(members) and not staff.active(record, kind)
                and all(moves.is_test_profile_member(row, kind) for row in members))

    ready: list[str] = []
    for role, group, _, _ in moves.PROFILE_ROLES:
        if groups[group] != 1 or role not in ("unit", "showrunner", "producer"):
            continue
        if not pilot_group(role):
            continue
        owner = models_registry.resolve_profile_owner(role, "", record)
        try:
            _ = models_registry.resolve_owned_profile(owner, profile_snapshot)
        except ValueError:
            continue
        ready.append(group)
    if pilot_group("worker"):
        ready.append("workers")
    return tuple(ready)


def _pilot_live_members(record: staff.StaffSnapshot) -> str:
    kinds: tuple[staff.Kind, ...] = ("unit", "showrunner", "producer", "worker")
    names: dict[str, list[str]] = {}
    for kind in kinds:
        for row in staff.active(record, kind):
            if moves.is_test_profile_member(row, kind):
                continue
            names.setdefault(kind, []).append(row.name)
            if kind == "worker" and isinstance(row.role, staff.KnownWorkerRole):
                names.setdefault(row.role.value, []).append(row.name)
    return '<div hidden data-pilot-live-members="' + html.escape(json.dumps(names), quote=True) + '"></div>'


@models_registry.share_resolver_results()
def page(*, document_jobs: accounts.LocalRoleSessions | staff.StaffSnapshot | DocumentJobDisplay = DocumentJobDisplay.LIVE_ROLES,
         serve_move_form: bool = False) -> bytes:
    """Read the stored accounts status, then render the page."""
    try:
        snapshot = models_registry.RegistryReadSnapshot.read()
        context = RoleContextWindows.from_registry(snapshot.text)
    except (OSError, ValueError) as error:
        raise ValueError(f"Cannot read max context from the model registry. {error}") from error
    account_settings = conf.read("accounts")
    settings = conf.read("review_links")
    colors = account_colors.role_colors()
    with snapshot.share():
        configured = os.environ.get("CLAUDE_CONFIG_DIR")
        home = (agent_accounts.ClaudeConfigHome(Path(configured).expanduser(), agent_accounts.ClaudeConfigLayout.EXPLICIT)
                if configured else None)
        reading = accounts.read_status(source=accounts.AccountsPageUsage(home), include_models=True,
                                       include_upcoming_move_lines=False, account_config=account_settings)
    record = document_jobs if isinstance(document_jobs, staff.StaffSnapshot) else None
    pilot_enabled = moves.is_profile_pilot_registry(snapshot.path)
    pilot_record = (record if record is not None else staff.initial_snapshot()) if pilot_enabled else None
    pilot_groups = _pilot_next_groups(pilot_record, snapshot) if pilot_record is not None else ()
    if record is not None:
        document_jobs = _move_form_document_jobs(reading, record)
    if isinstance(document_jobs, accounts.LocalRoleSessions):
        reading = replace(reading, rows=tuple(_document_role_row(row, document_jobs, classify_live_workers=record is not None)
                                              for row in reading.rows))
    try:
        cleared = cleared_quotas(quota_state(review_link.review_root()))
        alerts = active_quotas(accounts.weekly_quotas(reading.rows), quota_alert_settings(settings), cleared)
    except (UnreadableQuotaState, InvalidQuotaThresholds) as error:
        reading = replace(reading, notes=(*reading.notes, str(error)), hand_steps=(*reading.hand_steps, str(error)))
        alerts = {}
    saved_moves = moves.read_move_progress()
    history, retryable = checked_move_history(saved_moves, reading)
    profiles = _role_profiles(snapshot.text)
    move_dialog = MOVE_DIALOG.format(profile_fields=MOVE_PROFILE_FIELDS, preview=MOVE_PREVIEW)
    with snapshot.share():
        arrivals = accounts.read_role_arrivals(history, reading.checked_at, account_config=account_settings)
        board = _board(reading, alerts, arrivals, context,
                       pilot_groups=pilot_groups, move_targets=True, account_settings=account_settings,
                       page_settings=settings, colors=colors)
    shown_after = timedelta(minutes=settings.whole(MOVES_SHOWN_AFTER_END_KEY))
    body = (moves_board(history, reading.checked_at, reading.zone, retryable=retryable, shown_after_end=shown_after, saved=saved_moves)
            + logins_board(reading, settings=account_settings, page_settings=settings, colors=colors)
            + github_unlock_board(reading, notice_days=account_settings.whole("github_unlock_notice_days"))
            + board
            + profiles + models_board(reading, colors=colors) + tokens_board(reading))
    refresh_seconds = settings.number("page_refresh_seconds")
    move_refresh_seconds = settings.number(MOVE_REFRESH_KEY)
    request_timeout = settings.whole("page_request_timeout_seconds")
    stop_timeout = request_timeout + account_settings.whole("group_stop_drain_seconds")
    retry_failure = html.escape(move_failure_text(moves.MoveFailureKind.OTHER), quote=True)
    retry_refusals = html.escape(json.dumps([*(reason.value for reason in moves.MoveRetryRefusal), UNFINISHED_ACTION]), quote=True)
    endpoint = ' data-accounts-move-endpoint' if serve_move_form else ''
    resets = {row.label: (reset.isoformat(), _reset_text(reset, reading.zone))
              for row in reading.rows if (reset := accounts.profile_account_reset(row, reading.checked_at)) is not None}
    workers = next((row.label for row in reading.rows if accounts.CODEX_ROLE in row.selected_roles), "")
    body += (f'<div hidden data-profile-resets="{html.escape(json.dumps(resets), quote=True)}"'
             + f' data-role-accounts="{html.escape(json.dumps(reading.role_accounts), quote=True)}"'
             + f' data-workers-account="{html.escape(workers, quote=True)}"></div>')
    if pilot_record is not None:
        body += _pilot_live_members(pilot_record)
    return page_frame.complete_detail(('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            + '<meta name="viewport" content="width=device-width,initial-scale=1"><title>Accounts</title>'
            + f'{STYLE}</head><body><main data-refresh-seconds="{refresh_seconds}"'
            + f' data-move-refresh-seconds="{move_refresh_seconds}"'
            + f' data-request-timeout-seconds="{request_timeout}" data-stop-timeout-seconds="{stop_timeout}"'
            + f' data-retry-failure="{retry_failure}" data-retry-refusals="{retry_refusals}">'
            + page_frame.title("Accounts", "accounts", SCRIPT_VERSION)
            + f'<div data-accounts{endpoint}>{body}</div></main>' + POPUP + move_dialog + QUOTA_PANEL
            + moves_dialog(history, reading.zone, retryable=retryable) + role_moves_dialog() + active_faults(reading)
            + '<div class="tooltip model-tooltip" hidden aria-hidden="true"></div>'
            + f"<script>{SCRIPT}</script></body></html>").encode())


def render() -> bytes:
    """Render the page in a child process within `accounts_page_seconds`."""
    return render_with_facts().content


class RenderMode(StrEnum):
    ON_DEMAND = "start a fresh process"


def render_with_facts(program: accounts_ready.ReadyProgram | RenderMode = RenderMode.ON_DEMAND) -> AccountsRender:
    """Measure the child process and keep its finish time."""
    seconds = conf.read("review_links").number("accounts_page_seconds")
    started = time.perf_counter()
    try:
        if isinstance(program, accounts_ready.ReadyProgram):
            done = program.run(started + seconds)
        else:
            done = subprocess.run(CHILD, capture_output=True, timeout=seconds, check=False)
    except subprocess.TimeoutExpired as error:
        raise OSError(f"the page took longer than {seconds:g} s") from error
    elapsed = time.perf_counter() - started
    finished_at = time.time()
    if done.returncode:
        reason = done.stderr.decode(errors="replace").strip().splitlines()
        raise OSError(f"the page render exited {done.returncode}: {reason[-1] if reason else 'no message'}")
    return AccountsRender(done.stdout, elapsed, finished_at)


def main() -> int:
    if sys.argv[1:] == ["--ready"] and not accounts_ready.accept_request(LOAD_STARTED_NS):
        return 0
    _ = sys.stdout.buffer.write(page())
    return 0


STYLE = "<style>\n" + console_theme.CSS + console_theme.TOOLTIP_STYLE + page_frame.STYLE + setting_controls.SWITCH_STYLE + """
h2{margin:16px 0 4px}
section.mv-card{width:100%;box-sizing:border-box}
[data-accounts] .card>h2:first-child{margin-top:0}
.mv-current{padding-top:4px}
.mv-line{margin:0 0 6px;font-size:.93rem}
.mv-head{margin:0 0 9px;font-size:1rem}
.mv-head small{margin-left:10px;color:var(--ink-2);font-size:.82rem}
.mv-status{display:flex;flex-wrap:wrap;align-items:center;margin:0 0 10px;min-height:22px;font-size:.93rem}
.mv-status>strong{padding-right:11px}
.mv-status small{font-size:inherit;color:var(--ink-2);border-inline-start:1px solid var(--line);padding:0 11px}
.mv-count{display:inline-block;border-inline-start:1px solid var(--line);padding:0 11px;color:var(--ink-2)}
.mv-status .mv-stop{margin-left:auto}
.mv-status .mv-away{margin-left:auto;border:0;padding-right:0}
.mv-away b{display:inline-block;min-width:3.2ch;text-align:right;color:var(--ink);font-variant-numeric:tabular-nums}
.mv-names{display:flex;flex-wrap:wrap;gap:4px 18px;margin:0 0 10px;padding-left:92px;position:relative;font-size:.93rem;line-height:1.5}
.mv-names>span:first-child{position:absolute;left:0;color:var(--stage-color)}
.mv-name{overflow-wrap:anywhere}
.mv-bar{display:flex;gap:2px;height:7px;margin:0 0 14px;border-radius:5px;overflow:hidden}
.mv-card [data-move-stage]{--stage-color:var(--ink-2)}
.mv-card [data-move-stage="starting"]{--stage-color:light-dark(#245fa7,#79acf4)}
.mv-card [data-move-stage="running"]{--stage-color:light-dark(#00573c,#6bdeb6)}
.mv-card [data-move-stage="failed"]{--stage-color:var(--error)}
.mv-count b{color:var(--stage-color)}
.mv-bar>span{background:var(--stage-color,var(--ink-2))}
.mv-current:not([hidden])~.mv-current,.mv-attention{margin-top:10px;padding-top:10px;border-top:1px solid var(--line)}
.mv-attention summary{font-size:.93rem}
.mv-attention table{width:100%}
.mv-attention :is(th,td){padding-block:6px}
.mv-attention td:nth-child(3){color:var(--ink-2);white-space:nowrap}
.mv-attention td:last-child{white-space:nowrap}
.mv-action,[data-read-logins]{margin-left:8px;border:0;border-radius:7px;padding:3px 12px;background:var(--filter-selected-bg);
color:var(--filter-selected-ink);font:inherit;font-weight:600;cursor:pointer}
.mv-card>.lg-heading{margin-bottom:8px}
:is([data-close-move-progress],:is(#accounts-moves-dialog,#accounts-role-moves-dialog) [data-close]){
box-sizing:border-box;width:32px;height:32px;margin:-1px;
border:2px solid light-dark(#101010,#eee);border-radius:8px}
:is([data-close-move-progress],:is(#accounts-moves-dialog,#accounts-role-moves-dialog) [data-close]):focus-visible{
outline:2px solid var(--accent);outline-offset:2px}
[data-page-action="accounts-moves"],[data-page-action="accounts-role-moves"]{position:relative}
[data-moves-running]::after{content:"";position:absolute;inset-block-start:5px;inset-inline-end:5px;
width:6px;height:6px;border-radius:50%;background:var(--accent)}
.mv-dialog-result{display:flex;align-items:center;white-space:nowrap}
.mv-row-progress{min-width:108px}
.mv-row-progress .mv-bar{height:5px;margin:0 0 3px}
.mv-card .mv-action{background:var(--card);color:var(--ink);border:1px solid var(--ink-2);
font-weight:400;padding:5px 11px;line-height:18px}
.mv-card .mv-action:hover{background:var(--hover)}
.fable-dim{opacity:.4}
.mv-action:disabled,[data-read-logins]:disabled{opacity:.5;cursor:default}
.mv-card summary{width:fit-content;margin-left:-6px;padding:2px 6px;border-radius:4px;font-weight:700;cursor:pointer}
.mv-card :focus-visible{outline:2px solid var(--accent);outline-offset:2px}
:is(#accounts-moves-dialog,#accounts-role-moves-dialog){--column-gap:1.125rem;--table-font-size:.86rem;width:max-content;max-width:calc(100vw - 32px)}
#accounts-faults-dialog{width:min(1040px,calc(100vw - 32px))}
.mv-clear-all{display:flex;justify-content:flex-end;margin:0 0 8px}
.mv-clear{padding:5px 12px;border-radius:8px;background:var(--card);color:var(--ink);border:1px solid var(--line);
font:13px/18px system-ui,sans-serif;cursor:pointer}
.mv-clear:hover{background:var(--hover)}
#moves-clear-failure,#role-moves-clear-failure,#role-moves-read-failure{color:var(--error);margin:0 0 8px}
#accounts-faults-dialog td,#accounts-faults-dialog th{padding:4px 18px 4px 0;white-space:nowrap}
#accounts-faults-dialog td:first-child{white-space:normal;min-width:24ch}
#accounts-faults-dialog a{color:var(--accent)}
.fault-note{margin:12px 0 0;font-size:.93rem}
[data-role-history] td:nth-child(6),[data-moves-history] td:nth-child(3),[data-moves-history] .mv-line{white-space:normal;overflow-wrap:anywhere;min-width:16ch}
[data-moves-history] .mv-kept-stopped{margin:0;font-size:inherit}
[data-moves-history] td:nth-child(4){width:100%}
.card{--column-gap:1.125rem;--table-font-size:.86rem;width:fit-content;max-width:100%;padding-right:var(--column-gap)}
.lg-card,.github-unlock-card{box-sizing:border-box;width:895px;max-width:100%}
.github-unlock-card p{margin:0;font-weight:inherit;overflow-wrap:anywhere}
.github-unlock-card p + p{margin-top:4px}
.github-unlock-card p.muted{color:var(--ink-2)}
.lg-heading{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:4px}
.lg-heading h2{margin:0}
[data-read-logins]{font-size:.86rem}
[data-read-logins]:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.lg-next{margin:10px 0 0;font-size:.93rem}
[data-login-read-error]{margin:0 0 8px}
.models-card,.tokens-card{margin-top:24px}
.token-steps{margin-top:12px;padding-top:12px;border-top:1px solid var(--line);font-size:var(--table-font-size)}
.token-steps summary{width:fit-content;margin-left:-6px;padding:2px 6px;border-radius:4px;
font-size:.93rem;font-weight:700;cursor:pointer}
.token-steps summary::marker{color:var(--ink-2)}
.token-steps summary:focus-visible{outline:2px solid var(--accent);outline-offset:1px}
.token-steps[open] summary{margin-bottom:5px}
.token-steps ol{margin:0;padding-left:1.5rem}
.token-steps li + li{margin-top:5px}
.token-steps li::marker,.token-steps p{color:var(--ink-2)}
.token-steps code{overflow-wrap:anywhere}
.token-steps .token-command{display:block;white-space:pre;overflow-x:auto;overflow-wrap:normal;
scrollbar-color:var(--ink-2) var(--line);scrollbar-width:thin}
.token-steps p{margin:0}
.roles-table td{vertical-align:top}
[data-context-edit]{display:inline-flex;align-items:center;justify-content:center;vertical-align:middle;
min-width:24px;min-height:24px;margin-right:4px;padding:2px;border:0;border-radius:4px;
background:none;color:var(--ink-3);cursor:pointer}
[data-context-edit]:is(:hover,:focus-visible,[aria-pressed=true]){color:var(--ink)}
[data-context-editor]{display:grid;grid-template-columns:auto 1fr auto auto auto;align-items:center;gap:5px}
[data-context-draft]{justify-self:end}
[data-context-editor] .mv-action{margin:0;min-height:28px;padding-inline:9px}
[data-context-editor] [data-context-step]{min-width:26px;padding-inline:0}
.roles-table:not([data-context-editing]) [data-context-editor],.roles-table[data-context-editing] [data-context-value]{display:none}
.busy-cell{padding-top:6px;padding-bottom:2px}
.busy-line{display:block;overflow:visible}
.busy-line text{font-size:""" + f"{BUSY_LINE_LABEL_PX}px" + """;fill:var(--ink-3);text-anchor:middle}
.busy-base{stroke:var(--line)}.busy-tick{stroke:var(--ink-3)}
.not-running-slot{display:inline-block;width:20px;text-align:right}
.not-running{display:inline-grid;place-items:center;vertical-align:-2px;color:var(--warning);border-radius:4px;cursor:default}
.not-running svg{width:14px;height:14px}
/* The codex pair rows keep their tint in every sort; next to each other they show no line between them. */
tr.auto-pair+tr.auto-pair td{border-top-color:transparent}
.account-login-tooltip{position:fixed;transform:translateY(-50%);width:max-content;max-width:calc(100vw - 8px);
align-items:center;gap:10px;white-space:normal;overflow-wrap:anywhere}
.account-login-tooltip:not([hidden]){display:flex}
.account-login-tooltip::before{content:"";position:absolute;inset:0 100% 0 auto;width:10px}
.account-login-tooltip[data-left]::before{inset:0 auto 0 100%}
.account-login-tooltip button[data-copy-text]{display:inline-flex;align-items:center;flex:none;gap:5px;padding:4px 7px;
font:inherit;line-height:18px;color:var(--tooltip-ink);background:var(--tooltip-bg);white-space:nowrap;
border:1px solid color-mix(in srgb,var(--tooltip-ink) 55%,var(--tooltip-bg));border-radius:4px;cursor:pointer}
.account-login-tooltip button[data-copy-text]:hover{background:color-mix(in srgb,var(--tooltip-ink) 10%,var(--tooltip-bg))}
.account-login-tooltip button [hidden]{display:none}
[data-login-trigger]:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.account-login-tooltip button[data-copy-text]:focus-visible{outline:2px solid var(--tooltip-ink);outline-offset:2px}
.model-tooltip{position:fixed;width:max-content;white-space:pre;overflow:auto}
.model-tooltip.role-counts{text-align:right;font-variant-numeric:tabular-nums}
.model-tooltip.tip-text{white-space:normal;line-height:1.45}
:is([data-model-sessions],[data-role-counts],[data-tip]):focus-visible{outline:2px solid var(--accent);outline-offset:-2px}
/* A tooltip word or icon is smaller than a cell, so its ring sits outside it. */
span[data-tip]:focus-visible{outline-offset:1px;border-radius:3px}
table{border-collapse:collapse;font-size:var(--table-font-size);font-variant-numeric:tabular-nums}
/* Let the last sort arrow use the right padding of the card. */
.card .scroll{margin-right:calc(-1 * var(--column-gap));padding-right:var(--column-gap)}
th,td{padding:5px 0 5px var(--column-gap);white-space:nowrap}th:first-child,td:first-child{padding-left:0}
th{color:var(--ink-2);font-weight:600;border-bottom:1px solid var(--line)}
th[aria-sort]{cursor:pointer}
th[aria-sort]:focus-visible{outline:2px solid var(--accent);outline-offset:-2px}
.sort-label{position:relative}
.sort-arrow{--sort-arrow-gap:calc(var(--table-font-size) * .25);position:absolute;top:50%;
left:calc(100% + var(--sort-arrow-gap));transform:translateY(-50%);width:var(--table-font-size);text-align:center;visibility:hidden}
th.right .sort-arrow{left:auto;right:calc(100% + var(--sort-arrow-gap))}
th[aria-sort=ascending] .sort-arrow,th[aria-sort=descending] .sort-arrow{visibility:visible}
@media(min-width:1124px){
 .card[data-sort-table=accounts]{width:max-content;max-width:calc(100% + (100vw - 1124px) / 2)}
 .accounts-table{--column-gap:clamp(.4375rem,3.6vw - 2.25rem,.85rem)}
 /* Let the role and credits cells wrap at desktop widths. */
 .accounts-table td:is(:nth-child(8),:nth-last-child(2)){white-space:normal}
 .accounts-table .sort-arrow{--sort-arrow-gap:1px;width:auto;font-size:.75rem}
 .accounts-table th:last-child .sort-label{display:inline-flex;align-items:center;gap:.25em}
 .accounts-table th:last-child .sort-arrow{position:static;transform:none}
}
@media(1124px <= width < 1280px){
 .accounts-table th[data-account-sort="Fable resets"]{white-space:normal}
}
.left{text-align:left}.right{text-align:right}
tbody tr td{border-top:1px solid var(--line)}
.roles-table tbody tr[data-summary] td{border-top:1px solid var(--ink-3)}
tbody tr:hover td{background:var(--hover)}
.bold{font-weight:600}.success{color:var(--room)}.error{color:var(--error)}.warning{color:var(--warning)}
.accounts-table{--quota-green:light-dark(color-mix(in srgb,var(--room) 60%,var(--ink)),var(--room));
--reset-green:light-dark(color-mix(in srgb,var(--room) 60%,var(--ink)),
color-mix(in srgb,var(--room) 75%,var(--ink)));
--reset-orange:light-dark(color-mix(in srgb,var(--warning) 94%,var(--ink)),var(--warning))}
/* Reserve space in the three empty columns even when all readings are missing. */
.accounts-table:has(.weekly-unread) th:is(:nth-child(5),:nth-child(6),:nth-child(7)){min-width:7.5em}
.weekly-unread{display:block;width:0;position:relative;text-align:left;white-space:nowrap;color:var(--ink)}
.weekly-reset-ready{color:var(--reset-green)}
.weekly-reset-exhausted{color:color-mix(in srgb,var(--reset-green),var(--reset-orange) var(--reset-orange-weight))}
.inactive{color:var(--ink-3)}
.color-swatch{width:18px;height:18px;vertical-align:middle;background:var(--ink);border:1px solid var(--ink-3);border-radius:4px;cursor:pointer}
.color-picker{position:fixed;inset:auto;margin:0;padding:16px;width:280px;box-sizing:border-box;max-width:calc(100vw - 16px);
max-height:calc(100vh - 16px);overflow:auto;
border:1px solid var(--line);border-radius:12px;background:var(--card);color:var(--ink);box-shadow:0 4px 20px var(--edge)}
.color-picker label{display:block;margin:10px 0 6px}.color-title{font-weight:600;margin-bottom:12px}
.color-picker input,.color-picker button{font:inherit}
.color-area{position:relative;height:132px;border:1px solid var(--ink-3);border-radius:6px;touch-action:none;
background:linear-gradient(to top,#000,transparent),linear-gradient(to right,#fff,transparent),var(--picked-hue)}
.color-cursor{position:absolute;width:10px;height:10px;box-sizing:border-box;border:2px solid #fff;
border-radius:50%;box-shadow:0 0 0 1px #000;transform:translate(-50%,-50%);pointer-events:none}
.color-picker .sr-only,.move-dialog .sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip-path:inset(50%)}
.color-picker input[type=range]{display:block;width:100%;height:16px;margin:4px 0;appearance:none;
border:1px solid var(--ink-3);border-radius:8px;box-sizing:border-box;
background:linear-gradient(to right,#f00,#ff0,#0f0,#0ff,#00f,#f0f,#f00)}
.color-picker input[type=range]::-moz-range-thumb{width:12px;height:22px;border:2px solid var(--ink);
border-radius:4px;background:var(--card)}
.color-picker input[type=range]::-webkit-slider-thumb{appearance:none;width:12px;height:22px;border:2px solid var(--ink);
border-radius:4px;background:var(--card)}
.color-preview{height:56px;margin-top:12px;border:1px solid var(--ink-3);border-radius:6px}
.color-picker input[type=text]{box-sizing:border-box;width:100%;padding:8px;margin-bottom:12px;border-radius:6px;
background:var(--bg);color:var(--ink);border:1px solid var(--line)}
.color-actions{display:flex;gap:8px}.color-actions button{flex:1;padding:7px;border:1px solid var(--line);border-radius:6px;
background:var(--bg);color:var(--ink);cursor:pointer}
.color-actions button:disabled{opacity:.5;cursor:default}
.color-save-error{color:var(--error);overflow-wrap:anywhere}
.color-swatch:focus-visible,.color-picker :focus-visible{outline:2px solid var(--accent);outline-offset:3px}
/* A thin red or amber digit falls under 4.5:1; the heavier stroke keeps it at the token contrast. */
.error,.warning{font-weight:600}
.fable-positive > :is(.error,.warning){font-weight:inherit}
.next-cell{white-space:nowrap}.next-muted{color:var(--ink-2)}
.next-button{display:inline-flex;vertical-align:middle;margin-left:5px;padding:2px;border:0;border-radius:4px;
background:transparent;color:var(--ink-2);cursor:pointer}
.next-button:focus-visible{background:var(--hover)}
.next-button svg,.next-minus svg{width:14px;height:14px;vertical-align:middle}
.move-dialog{--move-next-width:min(330px,calc(100vw - 16px));position:fixed;inset:auto;margin:0;
width:fit-content;min-width:var(--move-next-width);max-width:calc(100vw - 16px);
max-height:calc(100vh - 16px);overflow:auto;padding:14px 16px;box-sizing:border-box;
border:1px solid var(--line);border-radius:10px;background:var(--card);color:var(--ink);box-shadow:0 4px 20px var(--edge);
font-size:.86rem;font-variant-numeric:tabular-nums}
.move-dialog::backdrop{background:transparent}
.move-title{font-size:.98rem;font-weight:600}
.move-current{margin:2px 0 12px;color:var(--ink-2)}
.move-group{margin:0 0 14px;padding:0;border:0;min-width:0}
.move-group legend{margin:0 0 4px;padding:0;font-size:.74rem;font-weight:600;color:var(--ink-2)}
.move-choice{display:flex;align-items:center;gap:9px;margin:0 -8px;padding:5px 8px;border-radius:6px}
.move-choice:has(>input:checked){background:var(--hover)}
.move-choice input[type=radio],.move-measure input{appearance:none;flex:none;box-sizing:border-box;width:14px;height:14px;margin:0;
border:1.5px solid var(--ink-2);border-radius:50%}
.move-choice input:checked,.move-measure input:checked{border-color:var(--accent);
background:radial-gradient(circle,var(--accent) 0 3.2px,transparent 3.8px)}
.move-choice:has(>input:disabled){opacity:.5}
.move-name{font-weight:600}.move-left{margin-left:auto;color:var(--ink-2);text-align:right}
.move-left.warning{color:var(--warning)}.move-left.error{color:var(--error)}
.move-head{display:flex;gap:9px;padding:0 0 2px;font-size:.74rem;color:var(--ink-2);white-space:nowrap}
.move-head>:first-child{margin-right:auto;font-weight:600}
/* The head labels are smaller than the rows; widths in rem keep both columns on one right edge. */
.move-all{width:calc(5.2 * .86rem);text-align:right}.move-fable{width:calc(4.2 * .86rem);text-align:right}
.move-choice .move-all{margin-left:auto}.move-choice .move-fable{margin-left:0}
.move-reason{margin:0 0 4px 23px;color:var(--ink-2)}
.move-task{margin:0 0 12px;color:var(--ink-2);text-wrap:balance}
/* The dialog grows to fit a choice line; the text paragraphs wrap and add no width. */
.move-choice,.move-head{white-space:nowrap}
.move-current,.move-hint,.move-error,.move-reason,.move-task{contain:inline-size}
.move-percent{display:grid;grid-template-columns:auto 1fr;column-gap:9px;row-gap:6px}
.move-percent-body{display:contents}.move-measures{grid-column:2}
.move-measures{display:flex;gap:16px}
.move-measure{display:flex;align-items:center;gap:9px;cursor:pointer}
.move-when{display:flex;align-items:center;gap:7px}
.move-when input{appearance:textfield;box-sizing:border-box;width:3.8em;padding:3px 6px;border:1px solid var(--line);
border-radius:6px;background:var(--bg);color:var(--ink);font:inherit;text-align:right}
.move-when input::-webkit-inner-spin-button,.move-when input::-webkit-outer-spin-button{appearance:none}
.move-hint{margin:0 0 12px;padding-top:10px;border-top:1px solid var(--line);color:var(--ink-2);line-height:1.45}
.move-hint .error{color:var(--error)}
.move-error{margin:0 0 12px;color:var(--error);overflow-wrap:anywhere}
.move-actions{display:flex;align-items:center;gap:8px}
.move-actions button{padding:5px 14px;border:1px solid var(--line);
border-radius:7px;background:none;color:inherit;
font:inherit;font-weight:600;cursor:pointer}
.move-actions button:disabled{opacity:.5;cursor:default}
.move-actions [data-move-submit]{border-color:var(--filter-selected-bg);background:var(--filter-selected-bg);color:var(--filter-selected-ink)}
.move-actions [data-move-cancel]{margin-left:auto;border-color:var(--ink-3)}
.move-dialog :focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.move-choice[hidden],.move-measure[hidden]{display:none}
.move-dialog form>[data-move-preview]:not([hidden]){display:flex;flex-direction:column;min-height:0}
.move-dialog[data-profile-mode]{inset:8px;margin:auto;width:var(--move-next-width)}
.move-dialog[data-profile-mode] [data-move-submit]{border-color:var(--ink-2)}
.move-dialog[data-profile-mode] .move-current{margin-bottom:14px}
.move-dialog[data-profile-mode] .move-preview-rows{max-height:188px;scrollbar-gutter:auto}
.move-dialog[data-profile-mode] [data-move-accounts]{max-height:26dvh;min-height:0;overflow:auto}
.move-dialog[data-profile-mode] .move-hint{min-height:calc(11px + 3lh);text-wrap:balance}
/* The window keeps the height of its opening. The list of members takes the change of the other parts. */
.move-dialog[data-profile-mode] form{display:flex;flex-direction:column;height:100%}
.move-dialog[data-profile-mode] form>*{flex-shrink:0}
.move-dialog[data-profile-mode] form>[data-move-preview]:not([hidden]){flex-shrink:1;min-height:76px}
.move-dialog[data-profile-mode] form>[data-move-preview][data-sessions]{
 --row-height:calc(1lh + 9px);min-height:calc(1lh + 8px + var(--row-height))}
.move-dialog[data-profile-mode] [data-sessions] .move-preview-rows{
 height:calc(min(2,var(--sessions)) * var(--row-height));max-height:none;margin-bottom:0}
[data-move-preview][data-sessions] .move-preview-status{min-height:1lh}
[data-move-preview][data-sessions]+.move-footer [data-move-hint]{display:block}
.move-dialog[data-profile-mode] .move-choice:has([data-move-reset]){column-gap:5px;white-space:normal}
.move-dialog[data-profile-mode] [data-move-reset-time]{flex-shrink:0;max-width:55%}
.move-footer{display:contents}
.move-dialog[data-profile-mode] .move-footer{display:block;position:sticky;bottom:-14px;margin-top:auto;background:var(--card);box-shadow:0 0 0 2px var(--card)}
.move-dialog[data-profile-mode] .move-footer{margin-inline:-8px;padding-inline:8px}
.move-dialog[data-profile-mode] .move-actions{padding-block:6px}
.move-dialog[data-profile-mode] [data-move-accounts] .move-choice{margin-inline:0;padding-inline:0}
.move-dialog[data-profile-mode]:not([data-profile-fable]) .move-fable{display:none}
.move-profile-fields{position:relative;display:grid;grid-template-columns:minmax(0,max-content) minmax(max-content,1fr);
align-items:start;gap:8px 6px;margin:0 0 14px}
.move-profile-fields[hidden]{display:none}
.move-profile-fields label{display:grid;gap:4px;min-width:0}
.move-profile-fields :is(select,input){box-sizing:border-box;width:100%;min-width:0;padding:5px 6px;font:inherit;
color:var(--ink);background:var(--card);border:1px solid var(--ink-2);border-radius:4px;color-scheme:inherit}
.move-profile-fields select{padding-inline:4px 2px}
.move-model-field{min-width:0}
.move-model-input,.move-model-width{display:grid;min-width:0}
.move-model-input{position:relative}
.move-model-input>*,.move-model-width>*{grid-area:1/1}
.move-model-width{visibility:hidden;overflow:hidden;white-space:nowrap;padding-inline:25px 8px}
.move-model-input input{width:0;min-width:100%;padding-inline-start:24px}
.move-model-input svg{width:13px;height:13px;align-self:center;margin-inline-start:7px;color:var(--ink-2);pointer-events:none}
.move-model-options{position:absolute;z-index:1;top:100%;left:0;width:max-content;max-width:100%;max-height:min(165px,32dvh);
box-sizing:border-box;overflow:auto;scrollbar-gutter:stable;list-style:none;margin:4px 0 0;padding:3px;background:var(--card);border:1px solid var(--line);
border-radius:5px;box-shadow:0 3px 12px var(--edge)}
.move-model-options li{padding:6px 4px;overflow-wrap:anywhere;cursor:pointer}
.move-model-options li[aria-selected=true],.move-model-options li:hover{background:var(--hover)}
.move-model-options mark{background:transparent;color:var(--accent)}
.role-profiles:has(.role-profile-table){box-sizing:border-box;width:592px;padding:18px 12px 10px 18px}
.role-profiles h2{margin:0}
.role-profiles [data-pilot-profiles]{margin-top:8px}
.role-profile-table{width:100%;table-layout:auto;font-size:.86rem}
.role-profile-table :is(th,td){box-sizing:border-box;text-align:left;padding:1px 8px 1px 0;white-space:normal}
.role-profile-table thead th{padding-block:3px 4px}
.role-profile-table thead th:nth-child(1){width:28%}
.role-profile-table thead th:nth-child(2){width:11%}
.role-profile-table thead th:nth-child(3){width:24.5%}
.role-profile-table thead th:nth-child(4){width:11.5%}
.role-profile-table tbody :is(th,td){border:0}
.role-profile-table tbody tr+tr{border-top:1px solid var(--line)}
.role-profile-table :is(th,td):nth-child(3){padding-right:20px}
.role-profile-table td:last-child{padding-right:0;white-space:nowrap}
.role-profile-table [data-profile-member] th{padding-left:32px}
.role-profile-table [data-profile-override] th{font-weight:400}
.role-profile-table [data-pilot-role] th{padding-left:16px;white-space:nowrap}
.role-profile-table [data-pilot-role]:has([data-role-toggle]){cursor:pointer}
.role-profiles [data-pilot-profiles] button[data-role-toggle]{margin:0 0 0 -16px;border:0;padding:0;
background:none;font:inherit;color:inherit}
[data-role-toggle] span{display:inline-block;width:16px;text-align:left}
.role-profile-table small{color:var(--ink-2);white-space:nowrap}
.role-profiles [data-pilot-profiles] button{margin-left:0;padding:2px 7px;border-radius:6px;
border:1px solid var(--filter-selected-bg);background:var(--filter-selected-bg);color:var(--filter-selected-ink);
font:inherit;font-size:.82rem;line-height:1.35;font-weight:600;cursor:pointer}
.role-profiles [data-pilot-profiles] button+button{margin-left:6px}
.role-profiles [data-pilot-profiles] button[data-move-profile-entry=remove]{border-color:var(--line);
background:var(--card);color:var(--ink-2)}
.role-profiles [data-pilot-profiles] button:disabled{opacity:.5;cursor:default}
[data-pilot-profiles] [data-move-running]{margin-left:0}
button.move-failed[data-workers-move]{width:9rem}
[data-accounts] button.move-failed,.role-profiles button.move-failed,.role-profiles [data-pilot-profiles] button.move-failed{display:-webkit-box;
-webkit-box-orient:vertical;-webkit-line-clamp:3;overflow:hidden;margin:4px 0 0;
border:0;padding:0;background:none;color:var(--error);font:inherit;font-size:.82rem;text-align:left;
white-space:normal;overflow-wrap:anywhere;cursor:pointer}
[data-accounts] button.move-failed.warning,.role-profiles button.move-failed.warning{color:var(--warning)}
.move-preview-status{display:flex;justify-content:space-between;gap:8px;margin:0 0 8px}
.move-preview-status span+span{color:var(--ink-2)}
.move-preview-rows{min-height:0;max-height:20rem;overflow:auto;scrollbar-gutter:stable;
margin:0 0 12px;padding:0;list-style:none}
.move-preview-rows li{padding:7px 0;border-top:1px solid var(--line);overflow-wrap:anywhere}
.move-dialog[data-profile-mode] .move-preview-rows li{padding:4px 0}
.move-preview-rows p{margin:2px 0;color:var(--ink-2)}
.move-row-values{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,15em),1fr));gap:0 12px}
.role-profiles ul{list-style:none;padding:0;margin:0}
.role-profiles li + li{margin-top:5px}
.role-profiles button{margin-left:6px}
[data-move-member-mark]{margin-left:6px}
.quota-icon{display:inline-grid;place-items:center;vertical-align:middle;width:22px;height:22px;margin:-3px 5px -3px 0;
padding:2px;border:0;border-radius:5px;background:transparent;cursor:pointer}
.quota-icon svg{width:16px;height:16px}
[data-quota-level=warning]{color:var(--warning)}[data-quota-level=urgent]{color:var(--error)}
.quota-icon:hover{background:var(--hover)}
.quota-icon[aria-expanded=true]{box-shadow:0 0 0 2px var(--accent)}
.quota-icon:focus-visible,.quota-panel button:focus-visible{outline:2px solid var(--accent);outline-offset:1px}
.quota-panel{position:fixed;z-index:5;width:250px;max-width:calc(100vw - 16px);padding:11px 14px;
border:1px solid var(--line);border-radius:11px;background:var(--hover);color:var(--ink);box-shadow:0 4px 20px var(--edge);font-size:.86rem}
.quota-panel p{color:var(--ink-2);margin:2px 0 10px;font-size:.76rem}
.quota-panel button{border:0;border-radius:7px;padding:5px 14px;background:var(--filter-selected-bg);
color:var(--filter-selected-ink);font:inherit;font-weight:600;cursor:pointer}
.hand-steps{list-style:none;padding:0;margin:12px 0 0;font-size:.86rem}
.hand-steps li{padding:2px 0;color:var(--warning)}.hand-steps li::before{content:"• "}
</style>"""

POPUP = '''<dialog class="color-picker" aria-labelledby="color-title" data-color-picker>
<div id="color-title" class="color-title">Color</div>
<div class="color-area" data-color-area role="slider" tabindex="0" aria-label="Saturation and brightness"
aria-valuemin="0" aria-valuemax="100" aria-valuenow="0"
aria-describedby="color-area-help"><span class="color-cursor" data-color-cursor></span></div>
<span id="color-area-help" class="sr-only">Left and right change saturation. Up and down change brightness.</span>
<label for="account-color-hue">Hue</label>
<input type="range" id="account-color-hue" min="0" max="360" step="1" value="0">
<div class="color-preview" data-color-preview role="img" aria-label="Picked color"></div>
<label for="account-color-value">Hex color</label>
<input type="text" id="account-color-value" value="#000000" pattern="#[0-9a-fA-F]{6}"
maxlength="7" spellcheck="false" autocomplete="off" required>
<div class="color-actions"><button type="button" data-color-try>Try</button>
<button type="button" data-color-save>Save</button>
<button type="button" data-color-cancel>Cancel</button></div></dialog>'''

MOVE_PROFILE_FIELDS = """<fieldset class="move-group move-profile-fields" data-pilot-fields hidden disabled>
<legend class="sr-only">Role profile</legend>
<div class="move-model-field"><label>Model<span class="move-model-input">
<span class="move-model-width" data-model-width aria-hidden="true"></span>
<input type="text" role="combobox" data-pilot-model
aria-autocomplete="list" aria-controls="move-model-options" aria-expanded="false" autocomplete="off" spellcheck="false">
<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true">
<circle cx="6.5" cy="6.5" r="4"/><path d="m9.5 9.5 4 4"/></svg></span></label></div>
<label>Effort<select data-pilot-effort></select></label>
<ul class="move-model-options" id="move-model-options" role="listbox" aria-label="Models" hidden></ul>
</fieldset>"""

MOVE_PREVIEW = """<section data-move-preview hidden aria-label="Move preview">
<p class="move-preview-status"><span data-move-preview-count role="status"></span>
<span data-move-scroll-cue hidden aria-hidden="true">Scroll for more members</span></p>
<ul class="move-preview-rows" data-move-preview-rows tabindex="0" aria-label="Members in the move"></ul>
</section>"""

MOVE_DIALOG = """<dialog class="move-dialog" aria-labelledby="move-title" data-move-dialog>
<form novalidate>
<div id="move-title" class="move-title"></div>
<p class="move-current" data-move-current></p>
{profile_fields}
<fieldset class="move-group" data-move-accounts><legend class="sr-only">Move to</legend>
<div class="move-head" aria-hidden="true"><span>Move to</span><span class="move-all">all models</span><span class="move-fable">Fable</span></div>
<div data-move-choices></div><p class="move-reason" data-move-capacity-note hidden></p></fieldset>
<p class="move-task" role="status" data-move-task-note hidden></p>
<fieldset class="move-group" data-move-when><legend>When</legend>
<label class="move-choice"><input type="radio" name="when" value="now">now</label>
<label class="move-choice"><input type="radio" name="when" value="reset" data-move-reset>
<span>when <span class="move-name" data-move-reset-name></span> resets</span><span class="move-left" data-move-reset-time></span></label>
<p class="move-reason" hidden data-move-reset-reason></p>
<div class="move-choice move-percent"><input type="radio" name="when" value="percent" aria-label="When the percent left is reached" data-move-percent-choice>
<div class="move-percent-body" data-move-percent-body>
<span class="move-when"><span><span class="move-name" data-move-source></span> has</span>
<input name="percent" aria-label="Percent left" type="number" inputmode="decimal" min="0" max="100" step="any" required>
<span>% left of</span></span>
<span class="move-measures"><label class="move-measure"><input type="radio" name="measure" value="all-models">all models</label>
<label class="move-measure"><input type="radio" name="measure" value="fable">Fable</label></span>
</div></div>
</fieldset>
{preview}
<div class="move-footer">
<p class="move-hint" data-move-instructions><span data-move-hint aria-live="polite"></span></p>
<p class="move-error" role="alert" hidden data-move-error></p>
<div class="move-actions">
<button type="button" data-move-cancel>Cancel</button>
<button type="submit" data-move-submit>Save</button>
</div></div></form></dialog>"""

QUOTA_PANEL = ('<div class="quota-panel" id="quota-panel" role="dialog" aria-labelledby="quota-title" hidden>'
               + '<strong id="quota-title"></strong><p data-quota-description></p>'
               + '<button type="button" data-quota-clear>Clear</button></div>')

SCRIPT = (
    page_frame.HELD_SEND_SCRIPT + page_frame.DETAIL_END_SCRIPT + page_frame.REFRESH_SCRIPT
    + page_frame.ACTION_STATUS_SCRIPT + page_frame.PAGE_SAVE_SCRIPT
    + latest_save.SCRIPT + page_frame.COPY_SCRIPT + "(() => {\n"
    + f"const contextMin={CONTEXT_MIN}, contextMax={CONTEXT_MAX}, contextStep={CONTEXT_STEP}, contextReserve={CONTEXT_RESERVE};\n"
    + f"const contextDefaultTrigger={CONTEXT_DEFAULT_TRIGGER};\n"
    + f"const contextAuto={json.dumps(autocompact.AUTO)}, contextDefaultTip={json.dumps(CONTEXT_DEFAULT_TIP)};\n"
) + r"""
let view = document.querySelector('[data-accounts]');
const contextTokens=new Intl.NumberFormat('en-US');
const contextShown=value=>Math.round(value/1000);
function contextSaveTip(value){
 const window=contextTokens.format(value+contextReserve);
 return `Saves ${window} so the session compacts at ${contextTokens.format(value)}`;
}
function setContextDraft(editor,tokens){
 const draft=editor.querySelector('[data-context-draft]');
 const automatic=tokens===contextAuto;
 const value=automatic ? contextDefaultTrigger : tokens;
 draft.dataset.contextDraft=String(tokens);
 draft.textContent=`${contextShown(value)}k`;
 const shown=contextShown(value)*1000;
 draft.nextElementSibling.textContent=automatic ? contextDefaultTip : contextSaveTip(shown);
 editor.querySelector('[data-context-step="-1"]').disabled=value<=contextMin;
 editor.querySelector('[data-context-step="1"]').disabled=value>=contextMax;
 editor.querySelector('[data-context-default]').disabled=automatic;
 editor.querySelector('[data-context-save]').disabled=!automatic && (shown<contextMin || shown>contextMax);
 showCountTooltip(hoveredCountCell ?? countCell(document.activeElement));
}
function restoreContextDraft(editor){
 const saved=editor.closest('td').querySelector('[data-context-value]');
 const window=saved.dataset.contextValue;
 setContextDraft(editor,window==='' ? contextAuto : Number(window)-contextReserve);
}
// Max context of each role shows the pressed window at once. A failed save shows the saved window again.
// The window is a token count as text, or '' for the automatic window.
const contextSaves=new Map();
function showContextWindow(role,window){
 const editor=[...view.querySelectorAll('[data-context-editor]')].find(node=>node.dataset.contextEditor===role);
 if(!editor) return;
 const saved=editor.closest('td').querySelector('[data-context-value]');
 const automatic=window==='';
 const value=automatic ? contextDefaultTrigger : Number(window)-contextReserve;
 saved.dataset.contextValue=window;
 saved.textContent=`${contextShown(value)}k`;
 saved.nextElementSibling.textContent=automatic ? contextDefaultTip : contextSaveTip(value);
 restoreContextDraft(editor);
}
function saveContext(editor,tokens){
 const role=editor.dataset.contextEditor;
 if(!contextSaves.has(role)){
  const saved=editor.closest('td').querySelector('[data-context-value]').dataset.contextValue;
  contextSaves.set(role,pageLatestSave({saved,show:window=>showContextWindow(role,window),
   send:async window=>{
    updates.abandon();showActionFailure(message);
    try{
     const body=new URLSearchParams({context_role:role,
      context_tokens:window==='' ? contextAuto : String(Number(window)-contextReserve)});
     const response=await heldFetch.setting(location.pathname,{method:'POST',signal:pageRequestSignal(),
      slot:'context/'+role,replace:true,itemName:role,buttonName:'Max context',
      headers:{'Content-Type':'application/x-www-form-urlencoded'},body});
     const result=await pageSaveReply(response);
     if(result.replaced) return result;
     if(result.applied && result.window===undefined) return window;
     if(result.state!=='saved' || !Number.isInteger(result.window)){
      throw new Error(result.reason || 'Max context could not be saved.');
     }
     noteSaveSuccess('Accounts');
     if(result.notice) showActionFailure(message,result.notice);
     return result.window===0 ? '' : String(result.window);
    }finally{
     updates.changed();
    }
   },
   failed:error=>showSaveFailure(message,'Accounts',error)}));
 }
 contextSaves.get(role)(tokens===contextAuto ? '' : String(Number(tokens)+contextReserve));
}
document.addEventListener('click',event=>{
 const button=event.target instanceof Element
  ? event.target.closest('[data-context-edit],[data-context-save],[data-context-step],[data-context-default]') : null;
 if(!button || button.disabled) return;
 if(button.hasAttribute('data-context-edit')){
  const table=button.closest('table');
  const editing=table.toggleAttribute('data-context-editing');
  button.setAttribute('aria-pressed',String(editing));
  if(editing) updates.abandon();
  else{
   table.querySelectorAll('[data-context-editor]').forEach(restoreContextDraft);
   updates.changed();void updates.refresh(true);
  }
  return;
 }
 const editor=button.closest('[data-context-editor]');
 const draft=editor.querySelector('[data-context-draft]');
 const tokens=draft.dataset.contextDraft;
 if(button.hasAttribute('data-context-save')){
  saveContext(editor,tokens===contextAuto ? contextAuto : String(contextShown(Number(tokens))*1000));
  return;
 }
 if(button.hasAttribute('data-context-default')){
  setContextDraft(editor,contextAuto);
  return;
 }
 const current=tokens===contextAuto ? contextDefaultTrigger : Number(tokens);
 const direction=Number(button.dataset.contextStep);
 const steps=(current-contextMin)/contextStep;
 const nextStep=direction>0 ? Math.floor(steps)+1 : Math.ceil(steps)-1;
 const value=Math.max(contextMin,Math.min(contextMax,contextMin+nextStep*contextStep));
 setContextDraft(editor,value);
});
let newestRequest = 0;
const loginTarget=node=>node instanceof Element
 ? node.closest('[data-login-trigger],.account-login-tooltip')?.closest('[data-account-name]') : null;
let loginCell=null, hoveredLoginCell=null;
function positionLoginTooltip(){
 if(!loginCell?.isConnected) return;
 const trigger=loginCell.querySelector('[data-login-trigger]'), tip=loginCell.querySelector('.account-login-tooltip');
 const box=trigger.getBoundingClientRect(), scroll=loginCell.closest('.scroll').getBoundingClientRect();
 tip.hidden=box.bottom<=0 || box.top>=innerHeight || box.right<=scroll.left || box.left>=scroll.right;
 if(tip.hidden) return;
 const {width,height}=tip.getBoundingClientRect(), gap=10, margin=4;
 const flip=box.right+gap+width>innerWidth-margin && box.left-gap-width>=margin;
 const left=flip ? box.left-gap-width : box.right+gap;
 tip.toggleAttribute('data-left',flip);
 tip.style.left=Math.max(margin,Math.min(left,innerWidth-width-margin))+'px';
 tip.style.top=Math.max(height/2+margin,Math.min(box.top+box.height/2,innerHeight-height/2-margin))+'px';
}
function showLoginTooltip(cell){
 if(loginCell!==cell){
  loginCell?.querySelector('.account-login-tooltip')?.remove();
  loginCell=cell;
  const template=cell?.querySelector('template');
  if(template) template.after(template.content.cloneNode(true));
 }
 positionLoginTooltip();
}
function updateLoginTooltip(){
 showLoginTooltip(loginTarget(document.activeElement) ?? hoveredLoginCell);
}
document.addEventListener('pointerover',event=>{
 const cell=loginTarget(event.target);
 if(cell && cell!==hoveredLoginCell){hoveredLoginCell=cell;updateLoginTooltip();}
});
document.addEventListener('pointerout',event=>{
 const cell=loginTarget(event.target);
 if(!cell || cell!==hoveredLoginCell || cell===loginTarget(event.relatedTarget)) return;
 hoveredLoginCell=null;
 updateLoginTooltip();
});
document.addEventListener('focusin',event=>{
 const cell=loginTarget(event.target);
 if(cell) showLoginTooltip(cell);
});
document.addEventListener('focusout',event=>{
 const cell=loginTarget(event.target);
 if(cell && cell!==loginTarget(event.relatedTarget)) queueMicrotask(()=>{
  if(cell===loginCell && cell!==loginTarget(document.activeElement)) updateLoginTooltip();
 });
});
document.addEventListener('keydown',event=>{
 if(event.key!=='Escape' || !loginCell) return;
 if(document.activeElement?.closest('.account-login-tooltip')) loginCell.querySelector('[data-login-trigger]').focus();
 hoveredLoginCell=null;
 showLoginTooltip(null);
});
addEventListener('scroll',positionLoginTooltip,{capture:true,passive:true});
addEventListener('resize',positionLoginTooltip);
function refreshedLoginCell(cell,fresh){
 if(!cell) return null;
 const trigger=cell.querySelector('[data-login-trigger]');
 const received=fresh.querySelector('#'+CSS.escape(trigger.id));
 if(received?.nextElementSibling?.innerHTML!==trigger.nextElementSibling.innerHTML) return null;
 return loginTarget(received);
}
function keepLoginTooltip(fresh){
 const nextCell=refreshedLoginCell(loginCell,fresh);
 hoveredLoginCell=refreshedLoginCell(hoveredLoginCell,fresh);
 if(!nextCell){showLoginTooltip(null);return;}
 const tip=loginCell.querySelector('.account-login-tooltip');
 // Keep the button that receives the pending Copy result.
 loginCell=nextCell;
 loginCell.append(tip);
}
const modelTooltip=document.querySelector('.model-tooltip');
const countCell=node=>node instanceof Element ? node.closest('[data-model-sessions],[data-role-counts],[data-tip]') : null;
// A sentence tooltip wraps at this width; a list tooltip keeps one line per item.
const tipWidth=320;
let hoveredCountCell=null, tooltipCountCell=null;
function positionCountTooltip(){
 const cell=tooltipCountCell;
 modelTooltip.hidden=true;
 if(!cell?.isConnected) return;
 const box=cell.getBoundingClientRect(), table=cell.closest('table').getBoundingClientRect();
 const scroll=cell.closest('.scroll').getBoundingClientRect();
 const left=Math.max(table.left,scroll.left,0), right=Math.min(table.right,scroll.right,innerWidth);
 const top=Math.max(table.top,scroll.top,0), bottom=Math.min(table.bottom,scroll.bottom,innerHeight);
 if(box.bottom<=top || box.top>=bottom || box.right<=left || box.left>=right) return;
 const {roleCounts,modelSessions}=cell.dataset;
 const tip=cell.hasAttribute('data-tip') ? document.getElementById(cell.getAttribute('aria-describedby'))?.textContent ?? '' : undefined;
 modelTooltip.classList.toggle('role-counts',roleCounts!==undefined);
 modelTooltip.classList.toggle('tip-text',tip!==undefined);
 modelTooltip.textContent=roleCounts ?? modelSessions ?? tip;
 modelTooltip.style.maxWidth=Math.min(right-left,tip===undefined ? Infinity : tipWidth)+'px';
 modelTooltip.style.maxHeight=(bottom-top)+'px';
 modelTooltip.hidden=false;
 const size=modelTooltip.getBoundingClientRect();
 const anchor=cell.closest('[data-context-editor]')?.getBoundingClientRect() ?? box;
 const beside=anchor.right+size.width<=right ? anchor.right : anchor.left-size.width;
 modelTooltip.style.left=Math.max(left,Math.min(beside,right-size.width))+'px';
 modelTooltip.style.top=Math.max(top,Math.min(box.top,bottom-size.height))+'px';
}
function showCountTooltip(cell){tooltipCountCell=cell;positionCountTooltip();}
document.addEventListener('pointerover',event=>{
 const cell=countCell(event.target);
 if(cell && cell!==hoveredCountCell){hoveredCountCell=cell;showCountTooltip(cell);}
});
document.addEventListener('pointerout',event=>{
 if(!hoveredCountCell || (countCell(event.target)!==hoveredCountCell && !modelTooltip.contains(event.target))) return;
 if(countCell(event.relatedTarget)===hoveredCountCell || modelTooltip.contains(event.relatedTarget)) return;
 const departed=hoveredCountCell;
 hoveredCountCell=null;
 if(tooltipCountCell===departed) showCountTooltip(countCell(document.activeElement));
});
document.addEventListener('focusin',event=>{
 const cell=countCell(event.target);
 if(cell) showCountTooltip(cell);
});
document.addEventListener('focusout',event=>{
 if(tooltipCountCell && countCell(event.target)===tooltipCountCell) showCountTooltip(hoveredCountCell);
});
addEventListener('scroll',event=>{if(event.target!==modelTooltip) positionCountTooltip();},{capture:true,passive:true});
addEventListener('resize',positionCountTooltip);
document.addEventListener('keydown',event=>{
 if(event.key==='Escape' && !modelTooltip.hidden){hoveredCountCell=null;showCountTooltip(null);}
});
const popup=document.querySelector('[data-color-picker]'), picker=popup.querySelector('#account-color-value');
const area=popup.querySelector('[data-color-area]'), hue=popup.querySelector('#account-color-hue');
const cursor=popup.querySelector('[data-color-cursor]'), preview=popup.querySelector('[data-color-preview]');
let saturation=0,brightness=0,dragging=null;
const clamp=value=>Math.max(0,Math.min(1,value));
function drawPick(value){
 picker.value=value;picker.setCustomValidity('');
 for(const action of popup.querySelectorAll('[data-color-try],[data-color-save]')) action.disabled=false;
 area.style.setProperty('--picked-hue','hsl('+hue.value+' 100% 50%)');
 cursor.style.left=saturation*100+'%';cursor.style.top=(1-brightness)*100+'%';
 area.setAttribute('aria-valuenow',Math.round(saturation*100));
 area.setAttribute('aria-valuetext','Saturation '+Math.round(saturation*100)+'%, brightness '+Math.round(brightness*100)+'%');
 preview.style.background=value;preview.setAttribute('aria-label','Picked color '+value);
}
function readHex(){
 if(!/^#[0-9a-f]{6}$/i.test(picker.value)){
  picker.setCustomValidity('Use a color in #rrggbb format.');
  for(const action of popup.querySelectorAll('[data-color-try],[data-color-save]')) action.disabled=true;
  return false;
 }
 const value=picker.value.toLowerCase();
 const rgb=[1,3,5].map(start=>parseInt(value.slice(start,start+2),16)/255);
 const [red,green,blue]=rgb, high=Math.max(...rgb),low=Math.min(...rgb),delta=high-low;
 if(delta){
  const sector=high===red ? (green-blue)/delta : high===green ? (blue-red)/delta+2 : (red-green)/delta+4;
  hue.value=(sector*60+360)%360;
 }
 saturation=high ? delta/high : 0;brightness=high;drawPick(value);return true;
}
function pickHSV(){
 const sector=Number(hue.value)/60,chroma=brightness*saturation;
 const second=chroma*(1-Math.abs(sector%2-1)),base=brightness-chroma;
 const channels=[[chroma,second,0],[second,chroma,0],[0,chroma,second],
  [0,second,chroma],[second,0,chroma],[chroma,0,second]][Math.floor(sector)%6];
 drawPick('#'+channels.map(value=>Math.round((value+base)*255).toString(16).padStart(2,'0')).join(''));
}
function pickPoint(event){
 const box=area.getBoundingClientRect();
 saturation=clamp((event.clientX-box.left)/box.width);brightness=clamp(1-(event.clientY-box.top)/box.height);pickHSV();
}
area.addEventListener('pointerdown',event=>{
 if(event.button!==0) return;
 event.preventDefault();area.focus();dragging=event.pointerId;
 if(event.isTrusted) area.setPointerCapture(event.pointerId);
 pickPoint(event);
});
area.addEventListener('pointermove',event=>{if(dragging===event.pointerId) pickPoint(event);});
for(const name of ['pointerup','pointercancel','lostpointercapture']) area.addEventListener(name,()=>{dragging=null;});
area.addEventListener('keydown',event=>{
 const step=event.shiftKey ? .1 : .01;
 if(event.key==='ArrowLeft') saturation=clamp(saturation-step);
 else if(event.key==='ArrowRight') saturation=clamp(saturation+step);
 else if(event.key==='ArrowUp') brightness=clamp(brightness+step);
 else if(event.key==='ArrowDown') brightness=clamp(brightness-step);
 else return;
 event.preventDefault();pickHSV();
});
hue.addEventListener('input',pickHSV);
hue.addEventListener('keydown',event=>{
 const step=event.shiftKey ? 10 : 1;
 if(['ArrowRight','ArrowUp'].includes(event.key)) hue.value=Number(hue.value)+step;
 else if(['ArrowLeft','ArrowDown'].includes(event.key)) hue.value=Number(hue.value)-step;
 else if(event.key==='Home') hue.value=0;
 else if(event.key==='End') hue.value=360;
 else return;
 event.preventDefault();pickHSV();
});
picker.addEventListener('input',readHex);
const pendingSaves=new Set(), queues=new Map();
const message=document.createElement('span');
message.className='color-save-error';message.dataset.colorSaveError='';message.hidden=true;
message.setAttribute('role','status');message.setAttribute('aria-live','polite');
document.querySelector('[data-page-status]').append(message);
let selected=null;
const moveDialog=document.querySelector('[data-move-dialog]'), moveForm=moveDialog.querySelector('form');
const moveChoices=moveForm.querySelector('[data-move-choices]'), moveWhen=moveForm.querySelector('[data-move-when]');
const moveError=moveForm.querySelector('[data-move-error]'), moveReset=moveForm.querySelector('[data-move-reset]');
const moveHint=moveForm.querySelector('[data-move-hint]');
const moveSubmit=moveForm.querySelector('[data-move-submit]'), moveCancel=moveForm.querySelector('[data-move-cancel]');
const movePercent=moveForm.elements.namedItem('percent');
const servedMoveForm=view.hasAttribute('data-accounts-move-endpoint');
// The browser keeps this action and repeats it until the server answers. The server knows a repeat by its request ID.
async function sendAccountAction(buttonName,body,requestTimeoutSeconds){
 const id=heldFetch.newId();
 const response=await heldFetch.setting(location.pathname,{method:'POST',
  ...(requestTimeoutSeconds ? {requestTimeoutSeconds} : {signal:pageRequestSignal()}),
  holdRequestId:id,itemName:'Accounts',buttonName,keepRefusal:true,
  headers:{'Content-Type':typeof body==='string' ? 'application/json' : 'application/x-www-form-urlencoded'},body});
 if(!response.ok) showRefusedActions(id);
 return response;
}
async function requestMove(action,fields){
 const body=JSON.stringify({action,...fields});
 const response=await (action==='preview'
  ? fetch(location.pathname,{method:'POST',signal:pageRequestSignal(),headers:{'Content-Type':'application/json'},body})
  : sendAccountAction(action==='cancel-profile-next' ? 'Cancel move' : 'Save',body));
 return moveReply(action,response);
}
async function moveReply(action,response){
 let result;
 try{result=await response.json();}catch{throw new Error('The server reply is unreadable.');}
 if(!response.ok){
  const failure=response.status<500 ? new PageSaveRefusal(result.reason) : new Error(result.reason);
  throw Object.assign(failure,{reason:result.reason,short_reason:result.short_reason,refused:result.state==='refused'});
 }
 if(action!=='preview' && !['moving','failed'].includes(result.state)) noteAccountSuccess('Accounts');
 return result;
}
const moveReadFailure='The Accounts move data could not be read.';
const moveEndpoint={
 readFailed:false,
 members:[],accounts:[],profiles:[],roles:[],model_labels:{},capacity:{},ready:false,
 queued_profiles:[],moves:[],receipts:[],
 preview_move:fields=>requestMove('preview',fields),
 apply_move:fields=>requestMove('submit',fields),
};
const movePreview=moveForm.querySelector('[data-move-preview]');
const movePreviewCount=movePreview.querySelector('[data-move-preview-count]');
const movePreviewRows=movePreview.querySelector('[data-move-preview-rows]');
const pilotFields=moveForm.querySelector('[data-pilot-fields]');
const pilotModel=pilotFields.querySelector('[data-pilot-model]');
const pilotEffort=pilotFields.querySelector('[data-pilot-effort]');
const modelOptions=pilotFields.querySelector('[role=listbox]');
let pilotEntry=null,pilotModelKey='',modelMatches=[],modelIndex=-1;
function updateMoveScrollCue(){
 movePreview.querySelector('[data-move-scroll-cue]').hidden=movePreviewRows.scrollHeight<=movePreviewRows.clientHeight;
}
new ResizeObserver(updateMoveScrollCue).observe(movePreviewRows);
const moveRequests=new Map();
// A move of this page, until the server names it.
const pressedMoves=new Map();
// Save can use the preview request of the window's choice before the reply comes.
let moveDraft=null, movePending=null, movePreviewRequest=0;
let moveDataReading=null, moveDataVersion=0;
// The open dialog's targets and the group's saved choice.
let moveButton=null, moveAccountButton=null, moveSaving=false, moveTargets=[];
let moveSaved={target:'',reset:'',resetText:'',percent:''};
let moveRefusals={};
const pendingMoves=new Set();
// Request ids of the scheduled moves that are being canceled.
const cancelingMoves=new Set();
// A pressed action leaves at the press, and the save runs after it. A failed save brings the action back.
function leaveAtPress(button,node=button){
 const focused=node.contains(document.activeElement);
 node.hidden=true;
 return ()=>{
  if(!node.isConnected) return;
  node.hidden=false;
  if(focused && document.activeElement===document.body) button.focus({preventScroll:true});
 };
}
const pendingCreditChanges=new Map(), quotaSaves=new Set();
let loginReading=false, loginReadError='';
const quotaPanel=document.querySelector('#quota-panel'), quotaClear=quotaPanel.querySelector('[data-quota-clear]');
let quotaButton=null;
const hold=()=>selected ? 'A color is being edited.' : moveButton ? 'An account move is being chosen.'
 : view.querySelector('[data-context-editing]') ? 'Max context is being edited.'
 : pendingSaves.size ? 'Colors are being saved.' : pendingMoves.size ? 'An account move is being saved.'
 : pendingCreditChanges.size ? 'Credit use is being saved.'
 : loginReading ? 'Login dates are being read.'
 : quotaSaves.size ? 'A quota alert is being cleared.' : quotaButton ? 'A quota alert is open.' : '';
const sortSelector='th[aria-sort]';
const sortKey=header=>header.dataset.accountSort ?? header.dataset.modelSort ?? header.dataset.roleSort;
const sortTables=new WeakMap();
const sortChoices=new Map();
function applySort(card){
 const name=card.dataset.sortTable;
 const headers=[...card.querySelectorAll(sortSelector)];
 if(!sortChoices.has(name)){
  let choice={column:card.dataset.sortDefault ?? 'model',reverse:false};
  try{
   const saved=JSON.parse(localStorage.getItem(name+'-sort'));
   if(saved && headers.some(header=>sortKey(header)===saved.column) && typeof saved.reverse==='boolean') choice=saved;
  }catch{}
  sortChoices.set(name,choice);
 }
 const chosenSort=sortChoices.get(name);
 const table=card.querySelector('table'), body=table.tBodies[0];
 const order=JSON.parse(card.dataset.sortOrders)[chosenSort.column+(chosenSort.reverse ? '-reverse' : '')] ?? [];
 if(card.dataset.detailColumns){
  sortGroupedRows(table,body,order,card.dataset.detailColumns.split(',').map(Number));
 }else{
  if(!sortTables.has(table)) sortTables.set(table,[...body.rows].filter(row=>!row.hasAttribute('data-summary')));
  const rows=sortTables.get(table), total=body.querySelector('[data-summary]');
  for(const index of order) body.insertBefore(rows[index],total);
 }
 for(const header of headers){
  const selected=sortKey(header)===chosenSort.column;
  const descending=header.hasAttribute('data-sort-descending')!==(selected && chosenSort.reverse);
  header.setAttribute('aria-sort',selected ? descending ? 'descending' : 'ascending' : 'none');
  header.querySelector('.sort-arrow').textContent=descending ? '▼' : '▲';
 }
}
function sortGroupedRows(table,body,order,columns){
 const nameCell=columns[0], total=body.querySelector('[data-summary]');
 if(!sortTables.has(table)){
  let group='';
  sortTables.set(table,[...body.rows].filter(row=>row!==total).map(node=>{
   group=node.cells[nameCell].textContent || group;
   return {node,group};
  }));
 }
 const sources=sortTables.get(table), details=new Map();
 for(const {node,group} of sources) if(node.cells[nameCell].textContent){
  details.set(group,columns.map(index=>node.cells[index].innerHTML));
 }
 for(const place of order){
  const {node,group}=sources[place.index];
  columns.forEach((index,offset)=>{
   const cell=node.cells[index], content=place.details ? details.get(group)[offset] : '';
   if(cell.innerHTML!==content) cell.innerHTML=content;
  });
  node.classList.toggle('account',place.details);body.insertBefore(node,total);
 }
}
function applySorts(){view.querySelectorAll('[data-sort-table]').forEach(applySort);}
function chooseSort(header){
 if(hold()) return;
 const card=header.closest('[data-sort-table]'), name=card.dataset.sortTable;
 if(name==='accounts'){
  hoveredLoginCell=null;
  showLoginTooltip(null);
 }
 const column=sortKey(header), prior=sortChoices.get(name);
 const chosenSort={column,reverse:prior.column===column ? !prior.reverse : false};
 sortChoices.set(name,chosenSort);
 try{localStorage.setItem(name+'-sort',JSON.stringify(chosenSort));}catch{}
 applySort(card);
}
document.addEventListener('click',event=>{
 const header=event.target instanceof Element ? event.target.closest(sortSelector) : null;
 if(header) chooseSort(header);
});
document.addEventListener('keydown',event=>{
 const header=event.target instanceof Element ? event.target.closest(sortSelector) : null;
 if(header && (event.key==='Enter' || event.key===' ')){event.preventDefault();chooseSort(header);}
});
applySorts();
// A refresh keeps each token's renewal steps open or closed as the viewer left them.
function keepOpenSteps(fresh){
 const open=new Set([...view.querySelectorAll('details[data-token][open]')].map(node=>node.dataset.token));
 for(const node of fresh.querySelectorAll('details[data-token]')) node.open=open.has(node.dataset.token);
}
function keepMoveDetails(fresh,old=view){
 const details=new Map([...old.querySelectorAll('[data-move-details]')].map(node=>[node.dataset.moveDetails,node]));
 for(const node of fresh.querySelectorAll('[data-move-details]')){
  const previous=details.get(node.dataset.moveDetails);
  if(!previous) continue;
  node.open=previous.open;
 }
}
const closedMoves=new Set();
const movesButton='[data-page-action="accounts-moves"]';
let moveTimer;
function countDownMoves(card){
 clearTimeout(moveTimer);
 if(!card) return;
 const now=Date.now();
 let next=Infinity;
 for(const clock of card.querySelectorAll('[data-move-expires]')){
  const row=clock.closest('.mv-current');
  const left=Number(clock.dataset.moveExpires)*1000-now;
  if(left<=0){row.remove();continue;}
  if(row.hidden) continue;
  const seconds=Math.ceil(left/1000);
  const digits=clock.querySelector('b');
  const text=Math.floor(seconds/60)+':'+String(seconds%60).padStart(2,'0');
  if(digits.textContent!==text) digits.textContent=text;
  next=Math.min(next,left-(seconds-1)*1000);
 }
 if(!card.querySelector('.mv-current')) card.remove();
 else card.hidden=!card.querySelector('.mv-current:not([hidden])');
 if(Number.isFinite(next)) moveTimer=setTimeout(()=>countDownMoves(card),Math.ceil(next));
}
function placeMoveProgress(){
 const card=view.querySelector('.mv-card');
 const entries=[...(card?.querySelectorAll('[data-move-batch]') ?? [])];
 const batches=new Set(entries.map(entry=>entry.dataset.moveBatch));
 for(const batch of closedMoves) if(!batches.has(batch)) closedMoves.delete(batch);
 for(const entry of entries) entry.parentElement.hidden=closedMoves.has(entry.dataset.moveBatch);
 countDownMoves(card);
 const running=card?.querySelectorAll('[data-move-active]').length ?? 0;
 markMoves(movesButton,'Moves',running,'running');
}
function markMoves(selector,name,running,state){
 const label=running ? name+': '+running+' '+state : name;
 for(const button of document.querySelectorAll(selector)){
  button.title=label;
  button.setAttribute('aria-label',label);
  button.toggleAttribute('data-moves-running',running>0);
 }
}
placeMoveProgress();
document.addEventListener('click',event=>{
 const button=event.target instanceof Element ? event.target.closest('[data-close-move-progress],[data-show-move-progress]') : null;
 if(!button) return;
 if(button.hasAttribute('data-close-move-progress')){
  for(const row of view.querySelectorAll('[data-move-batch]')) closedMoves.add(row.dataset.moveBatch);
  placeMoveProgress();
  document.querySelector(movesButton)?.focus({preventScroll:true});
  return;
 }
 closedMoves.delete(button.dataset.showMoveProgress);
 placeMoveProgress();
 const dialog=button.closest('dialog');
 dialog.addEventListener('close',()=>{
  const card=view.querySelector('.mv-card');
  card?.scrollIntoView({block:'nearest'});
  card?.querySelector('[data-close-move-progress]')?.focus({preventScroll:true});
 },{once:true});
 dialog.close();
});
function clearAccountRows(history,gone){
 const before=history.cloneNode(true);
 for(const row of gone) row.remove();
 const earlier=history.querySelector('[data-earlier-moves]');
 if(!earlier.querySelector('[data-move-row]')){
  if(earlier.querySelector('[data-show-move-progress]')){
   earlier.querySelector('.mv-clear-all')?.remove();
   earlier.querySelector('tbody[aria-label="Earlier moves"]')?.remove();
  }
  else earlier.innerHTML=history.querySelector('.mv-current') ? '' : '<p class="next-muted">No earlier moves.</p>';
 }
 return failed=>{if(failed && history.isConnected) history.replaceWith(before);};
}
function clearRoleRows(history,gone){
 const earlier=history.querySelector('[data-earlier-moves]');
 // Each request owns its placeholders, even when replies arrive in reverse order.
 const slots=gone.map(row=>{
  const slot=document.createComment('Clear');
  row.replaceWith(slot);
  return slot;
 });
 history.clearing=(history.clearing || 0)+1;
 const showRows=()=>{
  const empty=!earlier.querySelector('[data-move-row]');
  const all=earlier.querySelector('.mv-clear-all');
  if(all) all.hidden=empty;
  const table=earlier.querySelector('.scroll');
  if(table) table.hidden=empty && !table.querySelector('tbody[aria-label="Running moves"]');
  earlier.querySelector('.next-muted')?.remove();
  if(!table || table.hidden)
   earlier.insertAdjacentHTML('beforeend','<p class="next-muted">No earlier moves.</p>');
 };
 showRows();
 return failed=>{
  if(failed){
   slots.forEach((slot,i)=>slot.replaceWith(gone[i]));
   showRows();
  }else{
   slots.forEach(slot=>slot.remove());
   earlier.serverText=null;
  }
  history.clearing--;
 };
}
// The Moves and Active faults dialogs lie outside the refreshed view, so a refresh replaces their bodies apart.
// A clear acts at once: the rows leave the dialog before the server answers. A failed clear puts them back.
document.addEventListener('click',async event=>{
 const button=event.target instanceof Element ? event.target.closest('[data-clear-move]') : null;
 if(!button) return;
 const batch=button.dataset.clearMove, role=batch.startsWith('role:');
 const history=document.querySelector(role ? '[data-role-history]' : '[data-moves-history]');
 const failure=document.getElementById(role ? 'role-moves-clear-failure' : 'moves-clear-failure');
 failure.hidden=true;failure.textContent='';
 const rows=[...history.querySelectorAll('[data-move-row]')];
 const gone=batch==='all' || batch.startsWith('role:all:') ? rows : rows.filter(row=>row.dataset.moveRow===batch);
 let failed=false;
 const finishClear=role ? clearRoleRows(history,gone) : clearAccountRows(history,gone);
 try{
  const response=await sendAccountAction('Clear',new URLSearchParams({clear_moves:batch}));
  await pageSaveReply(response);
  noteAccountSuccess('Accounts');
 }catch(error){
  failed=true;
  showAccountFailure(failure,'Accounts',error);
 }finally{
  finishClear(failed);
  if(role){
   moveDataReading=null;moveDataVersion++;
   void readMoveReceipts();
  }else if(!hold()) void updates.refresh(true);
 }
});
document.addEventListener('click',async event=>{
 const button=event.target instanceof Element ? event.target.closest('[data-stop-move],[data-move-back]') : null;
 if(!button || button.disabled || button.hidden) return;
 const {stopMove,moveBack}=button.dataset;
 const form=new URLSearchParams({clear_moves:stopMove ? 'stop/'+stopMove : 'back/'+moveBack});
 const failure=button.closest('dialog') ? document.getElementById('moves-clear-failure') : message;
 const save={form}, back=leaveAtPress(button);
 pendingMoves.add(save);updates.abandon();
 showActionFailure(failure);
 try{
  // Stop waits for the admitted members, so its request has a longer time limit.
  const response=await (stopMove
   ? sendAccountAction('Stop move',form,Number(document.querySelector('[data-stop-timeout-seconds]').dataset.stopTimeoutSeconds))
   : sendAccountAction('Move back',form));
  await pageSaveReply(response);
  noteAccountSuccess('Accounts');
 }catch(error){
  back();showAccountFailure(failure,'Accounts',error);
 }finally{
  pendingMoves.delete(save);updates.changed();
  if(!hold()) void updates.refresh(true);
 }
});
function refreshMovesHistory(page){
 const old=document.querySelector('[data-moves-history]'), fresh=page.querySelector('[data-moves-history]');
 if(old && fresh){keepMoveDetails(fresh,old);old.replaceWith(fresh);}
 const faults=document.querySelector('[data-faults]'), freshFaults=page.querySelector('[data-faults]');
 if(faults && freshFaults) faults.replaceWith(freshFaults);
}
// A refresh keeps focus on the same summary or command of a token's renewal steps.
function keepStepFocus(){
 const steps=document.activeElement?.closest('details[data-token]');
 if(!steps) return null;
 const index=[...steps.querySelectorAll('summary,.token-command')].indexOf(document.activeElement);
 return ()=>[...view.querySelectorAll('details[data-token]')].find(node=>node.dataset.token===steps.dataset.token)
  ?.querySelectorAll('summary,.token-command')[index]?.focus({preventScroll:true});
}
function creditSwitches(label){
 return [...view.querySelectorAll('[data-credit-account]')].filter(button=>button.dataset.creditAccount===label);
}
function showLoginReadError(){
 const status=view.querySelector('[data-login-read-error]');
 if(status){status.textContent=loginReadError;status.hidden=!loginReadError;}
}
async function refresh(supersede=false,current=()=>true,pauseForTyping=()=>{}) {
  const request = ++newestRequest;
  const response = await fetch(servedMoveForm ? location.pathname+'?view=move-form' : location.pathname, {cache: 'no-store'});
  if (!response.ok) throw new Error('HTTP ' + response.status);
  const markup = await readCompleteDetail(response, 'The page has no accounts.');
  const pause = pauseForTyping();
  if (pause) await pause;
  if (!current()) return;
  const page = new DOMParser().parseFromString(markup, 'text/html');
  const fresh = page.querySelector('[data-accounts]');
  if (request !== newestRequest || !current()) return;
  const newer = reloadForNewScript(page, () => Boolean(hold()));
  if (newer || hold()) return newer;
  if (!fresh) throw new Error('The page has no accounts.');
  const top = scrollY;
  const creditAccount = document.activeElement?.dataset.creditAccount;
  const loginFocused = document.activeElement?.matches('[data-read-logins]');
  const loginFocus = document.activeElement;
  const loginTrigger = loginTarget(loginFocus)?.querySelector('[data-login-trigger]').id;
  const copyFocused = loginFocus?.matches('[data-copy-text]');
  const restoreFocus = countCell(document.activeElement) ? restoreFocusAfterRefresh() : keepStepFocus() || keepMoveFocus();
  keepOpenSteps(fresh);
  keepMoveDetails(fresh);
  if(page.querySelector('[data-page-facts][data-read-error]')){
   for(const cell of view.querySelectorAll('[data-context-cell]')){
    const received=fresh.querySelector(`[data-context-cell="${cell.dataset.contextCell}"]`);
    if(received && !received.querySelector('[data-context-value]')){
     received.replaceWith(cell.cloneNode(true));
    }
   }
  }
  const moving = movePeriod();
  keepLoginTooltip(fresh);
  view.replaceWith(fresh);view = fresh;
  if (movePeriod() !== moving) updates.restart();
  refreshMovesHistory(page);
  placeMoveProgress();
  renderMemberProfiles();
  void readMoveReceipts();
  applySorts();
  scrollTo({top, behavior: 'instant'});
  hoveredCountCell=null;
  restoreFocus?.();
  if(creditAccount) creditSwitches(creditAccount)[0]?.focus({preventScroll:true});
  if(loginFocused) view.querySelector('[data-read-logins]')?.focus({preventScroll:true});
  if(loginTrigger){
   if(copyFocused && loginFocus.isConnected) loginFocus.focus({preventScroll:true});
   else{
    const trigger=document.getElementById(loginTrigger);
    trigger?.focus({preventScroll:true});
    if(copyFocused) loginTarget(trigger)?.querySelector('[data-copy-text]')?.focus({preventScroll:true});
   }
  }
  positionLoginTooltip();
  showLoginReadError();
  showCountTooltip(countCell(document.activeElement));
  return pageRefreshFacts(page);
}
// A running move asks the server more often, so each stop and start shows at once.
function movePeriod(){
 const main=document.querySelector('main');
 return view.querySelector('[data-move-active]') || memberMoves().some(move=>move.state==='moving') ? main.dataset.moveRefreshSeconds : main.dataset.refreshSeconds;
}
const updates=createPageRefresh(refresh, movePeriod, hold);
function position(){
 if(!selected) return;
 const box=selected.getBoundingClientRect(), size=popup.getBoundingClientRect();
 popup.style.left=Math.max(8,Math.min(box.left,innerWidth-size.width-8))+'px';
 popup.style.top=Math.max(8,Math.min(box.bottom+8,innerHeight-size.height-8))+'px';
}
// Every swatch and word of one key, such as units on each units row, shows one color.
function swatches(key){return [...document.querySelectorAll('[data-color-key]')].filter(button=>button.dataset.colorKey===key);}
function words(key){return [...document.querySelectorAll('[data-color-text]')].filter(word=>word.dataset.colorText===key);}
function queue(key){
 if(!queues.has(key)) queues.set(key,[]);
 return queues.get(key);
}
function savedColor(key){return swatches(key)[0]?.dataset.savedColor || '';}
function pickerColor(button,value){return value || getComputedStyle(button).getPropertyValue('--ink').trim();}
function paint(key,value){
 for(const button of swatches(key)) button.style.background=value;
 for(const word of words(key)) word.style.color=value;
}
function restore(key){
 const pending=queue(key).at(-1);
 paint(key,pending ? pending.value : savedColor(key));
}
function close(restoreSaved){
 const button=selected;selected=null;
 if(restoreSaved) restore(button.dataset.colorKey);
 popup.close();button.focus({preventScroll:true});updates.changed();
}
document.addEventListener('click',event=>{
 const button=event.target instanceof Element ? event.target.closest('[data-color-key]') : null;
 if(!button) return;
 if(selected) close(true);
 selected=button;
 picker.value=pickerColor(button,queue(button.dataset.colorKey).at(-1)?.value || button.dataset.savedColor);
 readHex();
 popup.querySelector('#color-title').textContent='Change '+button.dataset.colorName+' color';
 popup.showModal();position();area.focus();updates.abandon();
});
popup.querySelector('[data-color-try]').addEventListener('click',()=>{if(readHex()) paint(selected.dataset.colorKey,picker.value);});
popup.querySelector('[data-color-cancel]').addEventListener('click',()=>close(true));
popup.addEventListener('cancel',event=>{event.preventDefault();close(true);});
popup.addEventListener('keydown',event=>{
 if(event.key==='Escape'){event.preventDefault();close(true);}
});
async function publish(save){
 const pending=queue(save.key);
 try{
  const response=await heldFetch.setting(location.pathname,{method:'POST',signal:pageRequestSignal(),
   headers:{'Content-Type':'application/x-www-form-urlencoded'},
   slot:'color/'+save.key,replace:true,itemName:save.name,buttonName:'Save',
   body:new URLSearchParams({key:save.key,value:save.value}).toString()});
  const result=await pageSaveReply(response);
  if(result.replaced) return;
  noteSaveSuccess('Accounts');
  for(const button of swatches(save.key)) button.dataset.savedColor=save.value;
 }catch(error){
  if(pending.at(-1)===save){
   const color=savedColor(save.key);
   paint(save.key,color);
   if(selected?.dataset.colorKey===save.key){picker.value=pickerColor(selected,color);readHex();}
   showSaveFailure(message,'Accounts',error,save.name+': '+pageSaveLine(error));
  }
 }finally{
  pending.splice(pending.indexOf(save),1);pendingSaves.delete(save);
  if(selected?.dataset.colorKey!==save.key) restore(save.key);
  updates.changed();
  if(!pendingSaves.size) void updates.refresh(true);
 }
}
popup.querySelector('[data-color-save]').addEventListener('click',()=>{
 if(!readHex()){picker.reportValidity();return;}
 const button=selected,key=button.dataset.colorKey,pending=queue(key);
 const save={key,name:button.dataset.colorName,value:picker.value};
 paint(key,save.value);pending.push(save);pendingSaves.add(save);
 showActionFailure(message);close(false);
 void publish(save);
});
addEventListener('resize',position);addEventListener('scroll',position,{passive:true});
function closeMoveDialog(){
 if(!moveButton || moveSaving) return;
 const button=moveButton;
 moveButton=null;moveAccountButton=null;moveDraft=null;movePending=null;movePreviewRequest++;
 moveDialog.close();button.setAttribute('aria-expanded','false');
 if(pilotEntry) closeModelOptions();
 const focus=button.isConnected ? button : findProfileEntry(button.dataset) ??
  (pilotEntry?.member ? [...view.querySelectorAll('[data-move-profile-entry=change]')].find(({dataset})=>
   dataset.moveSelectedMember===pilotEntry.member.id || dataset.moveProfileKey===pilotEntry.scope.profile_key) : null);
 pilotEntry=null;
 focus?.focus({preventScroll:true});updates.changed();
}
function moveAccountName(label,color){
 const name=document.createElement('span');
 name.className='move-name';name.textContent=label;
 if(color) name.style.color=color;
 return name;
}
function moveClearLabel(){
 return moveAccountButton?.hasAttribute('data-move-auto') ? 'auto' : 'No next move';
}
function moveChoiceFocus(){
 return moveChoices.querySelector(':checked') ?? moveChoices.querySelector('input:not(:disabled)');
}
function moveChoice([label,left,color,tone,fable,fableTone],target,disabled=false){
 const choice=document.createElement('label'), radio=document.createElement('input');
 choice.className='move-choice';radio.type='radio';radio.name='target';radio.value=label;
 radio.disabled=disabled;radio.checked=!disabled && label===target;
 choice.append(radio, label ? moveAccountName(label,color) : moveClearLabel());
 if(label){
  for(const [text,column,shade] of [[left,'move-all',tone],[fable,'move-fable',fableTone]]){
   const room=document.createElement('span');
   room.className='move-left '+column+(shade && shade!=='default' ? ' '+shade : '');room.textContent=text;
   choice.append(room);
  }
 }
 return choice;
}
function moveWhenChoice(value){
 return moveWhen.querySelector(`input[name=when][value=${value}]`);
}
function showMoveReset(label,color,resetText){
 const name=moveWhen.querySelector('[data-move-reset-name]');
 name.textContent=label;name.style.color=color;
 moveWhen.querySelector('[data-move-reset-time]').textContent=resetText;
}
function updateMoveWhen(){
 const label=moveChoices.querySelector(':checked')?.value ?? '';
 const target=moveTargets.find(([name])=>name===label);
 const saved=moveSaved.target===label && moveSaved.reset;
 const [reset,resetText]=saved ? [moveSaved.reset,moveSaved.resetText] : [target?.[6] ?? '',target?.[7] ?? ''];
 showMoveReset(label,target?.[2] ?? '',resetText);
 const workers=moveAccountButton.dataset.moveGroup==='workers';
 moveReset.closest('label').hidden=workers;
 moveReset.dataset.reset=reset;moveReset.disabled=workers || !reset;
 const reason=moveWhen.querySelector('[data-move-reset-reason]');
 reason.textContent=label+' has no known reset time.';reason.hidden=workers || !label || Boolean(reset);
 if(moveReset.disabled && moveReset.checked) moveWhenChoice('percent').checked=true;
 moveWhen.disabled=!label;
 updateMoveHint();
}
function updateMoveHint(){
 const label=moveChoices.querySelector(':checked')?.value;
 const when=moveWhen.querySelector('[name=when]:checked')?.value;
 const group=moveAccountButton.dataset.moveGroup;
 const refusal=when==='now' && moveRefusals?.[label]?.[group];
 const reason=moveRefusals===null ? 'The next moves cannot be read now.' :
  label===undefined ? 'Choose an account or '+moveClearLabel()+'.' : refusal;
 moveHint.classList.toggle('error',Boolean(refusal));
 moveSubmit.disabled=Boolean(reason);
 moveHint.removeAttribute('title');
 if(reason){saveUnavailable(reason);return;}
 if(!label){
  moveHint.replaceChildren(moveAccountButton.hasAttribute('data-move-auto')
   ? 'Save returns the workers to automatic Codex turns.' : 'Save removes the next move.');
  return;
 }
 const name=text=>moveAccountName(text,moveTargets.find(([account])=>account===text)?.[2] ?? '');
 const source=moveWhen.querySelector('[data-move-source]');
 const measure=moveForm.elements.namedItem('measure').value==='fable' ? 'Fable' : 'all models';
 moveHint.replaceChildren('Save moves the '+group+' to ',name(label),
  ...(when==='now' ? [' now.'] : when==='reset' ? [' when ',name(label),' resets.']
   : [' when ',moveAccountName(source.textContent,source.style.color),' has '+movePercent.value+'% left of '+measure+'.']));
}
function moveOption(text,value){
 const option=document.createElement('option');
 option.textContent=text;option.value=value;
 return option;
}
function profileEntry(text,group,action,member=''){
 const button=document.createElement('button');
 button.type='button';button.textContent=text;
 button.dataset.moveProfileEntry=action;button.dataset.moveGroup=group;button.dataset.moveSelectedMember=member;
 button.setAttribute('aria-haspopup','dialog');button.setAttribute('aria-expanded','false');
 return button;
}
function findProfileEntry({moveProfileEntry,moveGroup,moveProfileKey,moveSelectedMember,moveMemberMark}){
 const entries=[...view.querySelectorAll('[data-move-profile-entry]')].filter(({dataset})=>
  dataset.moveProfileEntry===moveProfileEntry && dataset.moveGroup===moveGroup &&
  dataset.moveProfileKey===moveProfileKey && dataset.moveSelectedMember===moveSelectedMember);
 return entries.find(({dataset})=>dataset.moveMemberMark===moveMemberMark) ?? entries[0];
}
function profileParts(profile){
 const [family,model,effort]=profile.split(':');
 return [family==='claude' ? 'Claude' : family==='codex' ? 'Codex' : '',model ?? '',effort ?? ''];
}
function profileModelLabel(family,model,compact){
 const labels=moveEndpoint.model_labels;
 const name=labels[family+':'+model] ?? model;
 if(compact && family==='claude'){
  const alias=Object.keys(labels).find(key=>key.startsWith('claude:') && labels[key]===name);
  if(alias) return alias.split(':')[1];
 }
 return name;
}
function profileDisplay(profile,compact=pilotEntry?.live){
 if(!profile) return [];
 const [family,model]=profile.split(':');
 const values=profileParts(profile);
 values[1]=profileModelLabel(family,model,compact);
 return values.filter(Boolean);
}
// The account, model and effort. The program shows without an account, or when the caller asks for it.
function profileLine(profile,account,compact=pilotEntry?.live,program=false){
 const [family,...setting]=profileDisplay(profile,compact);
 return [program || !account ? family : '',account,...setting].filter(Boolean).join(' · ');
}
const openProfileRoles=new Set();
try{
 for(const role of JSON.parse(sessionStorage.getItem('accounts-open-roles') || '[]')) openProfileRoles.add(role);
}catch{}
function workerChoices(member,targets,ready){
 const account=view.querySelector('[data-workers-account]').dataset.workersAccount;
 const canRun=label=>!pilotModelKey || ready.some(choice=>choice.label===label);
 const choices=canRun(account) ? targets.filter(([label])=>label===account) : [];
 if(canRun(member.account) || (!member.account && member.family==='codex')) choices.push(['','','','default']);
 return choices;
}
function renderPilotProfiles(card,history){
 const section=card.querySelector('[data-pilot-profiles]');
 const members=moveEndpoint.members.filter(member=>!member.profile_key);
 card.querySelector('[data-next-job-profiles]').hidden=!moveEndpoint.members.some(member=>member.profile_key && member.editable);
 section.hidden=false;
 const table=document.createElement('table'), body=table.createTBody();
 table.className='role-profile-table';table.setAttribute('aria-label','Role profiles');
 const headings=table.createTHead().insertRow();
 for(const label of ['role','family','model','effort','']){
  const cell=document.createElement('th');cell.scope='col';cell.textContent=label;headings.append(cell);
 }
 function addRow(name,profile,compact,override=false){
  const row=body.insertRow(), label=document.createElement('th');
  label.scope='row';label.textContent=name;row.append(label);
  if(override){
   row.dataset.profileOverride='';
   const badge=document.createElement('small');badge.textContent=' · Override';label.append(badge);
  }
  const values=profileDisplay(profile,compact);
  for(let index=0;index<3;index++) row.insertCell().textContent=values[index] ?? '—';
  return row;
 }
 for(const role of moveEndpoint.roles){
  const row=addRow(role.name,role.profile,role.live || !role.editable);
  row.dataset.pilotRole=role.role;
  const receipts=role.group ? undefined : history.get('role:'+role.role);
  const actions=row.insertCell(), move=memberMove({role:role.role},receipts);
  if(role.editable && move?.state!=='moving') actions.append(profileEntry('Move',role.role,'role'));
  if(move) actions.append(memberMoveState(role.role,move,profileEntry('',role.role,'role')));
  else if(receipts) actions.append(memberMoveMark(role.role,receiptState(receipts.at(-1))));
  const group=members.filter(member=>member.role===role.role);
  if(!group.length) continue;
  const toggle=document.createElement('button'), mark=document.createElement('span');
  toggle.type='button';toggle.dataset.roleToggle=role.role;
  mark.setAttribute('aria-hidden','true');toggle.append(mark,role.name);
  row.cells[0].replaceChildren(toggle);
  const children=[];
  function expand(open){
   toggle.setAttribute('aria-expanded',String(open));
   mark.textContent=open ? '▾' : '▸';
   for(const child of children) child.hidden=!open;
  }
  row.addEventListener('click',event=>{
   if(event.target.closest('[data-move-profile-entry]')) return;
   if(!openProfileRoles.delete(role.role)) openProfileRoles.add(role.role);
   expand(openProfileRoles.has(role.role));
   try{sessionStorage.setItem('accounts-open-roles',JSON.stringify([...openProfileRoles]));}catch{}
  });
  for(const member of group){
   const saved=history.get(member.id), retry=pendingRemoval(saved);
   const row=addRow(member.name,member.profile,member.live,member.override), actions=row.insertCell();
   children.push(row);row.dataset.profileMember=member.id;
   const current=memberMove({group:member.group,member:member.id},saved);
   if(current?.state==='moving'){
    actions.append(memberMoveState(member.id,current,profileEntry('',member.group,'change',member.id)));continue;
   }
   const move=profileEntry('Move',member.group,'change',member.id);
   move.setAttribute('aria-label','Move '+member.name);
   actions.append(move);
   if(member.override || retry){
    actions.append(profileEntry(retry ? 'Retry removal' : 'Remove',member.group,'remove',member.id));
   }
   if(current) actions.append(memberMoveState(member.id,current,
    profileEntry('',member.group,current.target.remove_override ? 'remove' : 'change',member.id)));
   else if(saved?.length) actions.append(memberMoveMark(member.id,receiptState(saved.at(-1))));
  }
  expand(openProfileRoles.has(role.role));
 }
 const scroll=document.createElement('div');scroll.style.overflowX='auto';scroll.append(table);
 section.replaceChildren(scroll);
}
function pendingRemoval(receipts){
 return receipts?.some(receipt=>receipt.target?.remove_override && receiptState(receipt)==='pending');
}
function showProfileReadStatus(){
 const card=view.querySelector('.role-profiles');
 if(!card) return;
 if(moveEndpoint.readFailed || moveEndpoint.ready) card.hidden=false;
 showActionFailure(card.querySelector('[data-profile-read-error]'),moveEndpoint.readFailed ? moveReadFailure : '');
 return card;
}
function renderMemberProfiles(){
 const card=showProfileReadStatus();
 if(!moveEndpoint.ready || !card) return;
 const restore=card.contains(document.activeElement) ? keepMoveFocus() : null;
 const history=Map.groupBy(moveEndpoint.receipts,receipt=>receipt.member_id);
 const states=new Map([...history].map(([id,receipts])=>[id,receiptState(receipts.at(-1))]));
 const launcher=card.contains(moveButton) ? moveButton : null;
 for(const role of ['designer','reviewer']){
  const defaultRow=view.querySelector(`[data-job-profile="${role}"]`);
  defaultRow.parentElement.querySelectorAll(`[data-named-job-role="${role}"]`).forEach(row=>row.remove());
  let previous=defaultRow;
  for(const job of moveEndpoint.members.filter(member=>member.group===role && member.editable)){
   const row=defaultRow.cloneNode(true);
   row.dataset.namedJobRole=role;
   row.dataset.jobProfile=job.profile_key;
   row.querySelector('strong').textContent=job.name;
   const button=row.querySelector('[data-move-profile-key]');
   button.dataset.moveProfileKey=job.profile_key;
   if(pendingRemoval(history.get(job.id))){
    button.dataset.moveProfileEntry='remove';button.textContent='Retry removal';
   }
   previous.after(row);previous=row;
  }
 }
 for(const row of view.querySelectorAll('[data-job-profile]')){
  const job=moveEndpoint.members.find(member=>member.profile_key===row.dataset.jobProfile);
  row.querySelector('[data-move-profile-key]').hidden=!job?.editable;
  if(job){
   const setting=row.querySelector('[data-job-setting]');
   setting.textContent=job.profile;setting.title=job.source;
  }
  const state=states.get(job?.id), button=row.querySelector('[data-move-profile-key]');
  const move=job && memberMove({profile_key:job.profile_key},history.get(job.id));
  row.querySelector('[data-move-member-mark]')?.remove();
  if(move){
   button.hidden ||= move.state==='moving';
   const again=button.cloneNode();
   again.hidden=false;again.dataset.moveProfileEntry=move.target.remove_override ? 'remove' : 'change';
   row.append(memberMoveState(job.id,move,again));
  }else if(state) row.append(memberMoveMark(job.id,state));
 }
 renderPilotProfiles(card,history);
 renderWorkersMove();
 const replacement=launcher && findProfileEntry(launcher.dataset);
 if(replacement){moveButton=replacement;replacement.setAttribute('aria-expanded','true');}
 restore?.();
}
function moveScopeKey(scope){return JSON.stringify(Object.entries(scope).sort());}
function memberMoves(){
 const moves=new Map(moveEndpoint.moves.map(move=>[moveScopeKey(move.scope),move]));
 for(const [key,move] of pressedMoves) moves.set(key,move);
 return [...moves.values()];
}
// The running, pending or failed move of a row. A saved failure keeps its row state after the server starts again.
function memberMove(scope,receipts=[]){
 const key=moveScopeKey(scope), move=memberMoves().find(move=>moveScopeKey(move.scope)===key);
 if(move && move.state!=='ended') return move;
 const latest=receipts.at(-1);
 if(latest?.target && receiptState(latest)==='failed') return latest;
}
function memberMoveState(id,move,again){
 if(move.state==='moving'){
  const mark=memberMoveMark(id,move.when ? 'saving' : move.target.remove_override ? 'removing' : 'moving');
  mark.tabIndex=-1;mark.dataset.moveRunning=moveScopeKey(move.scope);mark.moveEntry={...again.dataset};
  return mark;
 }
 again.dataset.moveMemberMark=id;again.dataset.moveState=move.state;again.className='move-failed '+moveStateTone(move.state);
 again.textContent=moveFailureText(move);again.title=move.reason || '';
 return again;
}
function moveFailureText(move){
 return (move.state==='pending' ? 'Pending: ' : move.target.remove_override ? 'Not removed: ' : 'Not moved: ')+(move.short_reason || move.reason || 'The move result is unavailable.');
}
function moveRowValues({role,member,profile_key}){
 const row=role ? moveEndpoint.roles.find(row=>row.role===role) :
  moveEndpoint.members.find(row=>row.id===(member ?? profile_key));
 return JSON.stringify([row?.profile,row?.account,row?.override]);
}
function workersNext(){
 return [...view.querySelectorAll('[data-next-button]')].find(button=>button.dataset.moveGroup==='workers');
}
function runningMove(scope){
 return [...view.querySelectorAll('[data-move-running]')].find(mark=>mark.dataset.moveRunning===scope);
}
// The account card starts a move of all test workers. That move has no row in Role profiles.
function renderWorkersMove(){
 const old=view.querySelector('[data-workers-move]'), focused=old && old===document.activeElement;
 old?.remove();
 const button=workersNext(), move=button && memberMove({role:'worker'});
 if(move){
  const again=button.cloneNode();
  again.removeAttribute('aria-label');
  const state=memberMoveState('workers',move,again);
  state.dataset.workersMove='';button.after(state);
  if(focused) state.focus({preventScroll:true});
 }else if(focused) button?.focus({preventScroll:true});
}
function memberMoveMark(id,state){
 const mark=document.createElement('span');
 mark.dataset.moveMemberMark=id;mark.dataset.moveState=state;
 mark.className=moveStateTone(state);
 mark.textContent=state[0].toUpperCase()+state.slice(1);
 return mark;
}
function pilotAccountFamily(account){
 return account?.match(/^(claude|codex)[1-9][0-9]*$/)?.[1];
}
// The account that a group uses for a program. The server reads the same one for a timed move.
function roleAccount(group,family){
 return JSON.parse(view.querySelector('[data-role-accounts]').dataset.roleAccounts)[group]?.[family];
}
function configurePilotMove(button,accountRole){
 const {moveProfileEntry,moveGroup:group,moveSelectedMember:id,moveProfileKey:key}=button.dataset;
 const entry=accountRole ? 'role' : moveProfileEntry;
 const member=moveEndpoint.members.find(member=>key ? member.profile_key===key : member.id===id);
 const role=accountRole ?? moveEndpoint.roles.find(role=>role.role===(member?.role ?? group));
 const profile=member?.profile ?? role.profile;
 const [profileFamily,model,effort]=profile.split(':');
 const family=member?.live ? member.family : profileFamily || member?.family;
 const documentRole=!member && !role.group;
 const nextJob=documentRole || Boolean(key);
 const liveRole=!member && !documentRole && Boolean(role.live);
 const profileMembers=member ? [member] : liveRole ? [] : moveEndpoint.members.filter(member=>
  !member.live && (role.role==='worker' ? member.group==='workers' : member.role===role.role && !member.override));
 const scope=key ? {profile_key:key} : member ? {group:member.group,member:member.id} : {role:role.role};
 const savedTarget=moveAccountButton?.dataset.nextTarget;
 const card=view.querySelector('[data-move-targets]');
 const nextAccount=savedTarget==='claude' && role.group==='workers' ?
  JSON.parse(card.dataset.nextSettings)?.workers?.[4] : savedTarget;
 // A test role uses the account that all its members use.
 const [memberAccount,...otherAccounts]=new Set(profileMembers.map(member=>member.account));
 const account=member ? member.account : !otherAccounts.length && pilotAccountFamily(memberAccount)===family ? memberAccount :
  roleAccount(role.group,family);
 const nextAccountFamily=pilotAccountFamily(nextAccount);
 const queuedAccount=nextAccountFamily && (nextAccountFamily===family || role.group==='workers') ?
  nextAccount : undefined;
 pilotEntry={entry,member,liveRole,nextJob,live:liveRole || Boolean(member?.live),currentAccount:account,role,profile,family,profileMembers,scope,
  targetFamily:profileFamily || family,account:queuedAccount,profileEdited:false,
  groupTiming:false,groupDraft:null,timing:'now',
  sessions:moveSessions(liveRole,role).length,hasSessionPreview:false};
 if(pilotEntry.sessions){
  movePreview.setAttribute('data-sessions','');
  movePreview.style.setProperty('--sessions',pilotEntry.sessions);
 }
 moveDialog.setAttribute('data-profile-mode','');
 moveForm.querySelector('#move-title').textContent=key ? 'Next '+(member?.name ?? key)+' job' :
  'Move '+(member?.name ?? role.name);
 const current=moveForm.querySelector('[data-move-current]');
 current.hidden=false;
 current.textContent='Current · '+profileLine(profile,account);
 if(documentRole) showMoveNote('[data-move-task-note]',
  'The next '+role.name+' job uses this. A job that runs now keeps its model.');
 pilotFields.hidden=entry==='remove';pilotFields.disabled=pilotFields.hidden;
 if(!member?.live && queuedAccount && nextAccountFamily!==profileFamily) selectPilotFamily(nextAccountFamily);
 else selectPilotModel(model,effort);
 moveWhenChoice('now').checked=true;
 movePercent.value=view.querySelector('[data-move-targets]').dataset.movePercent;
 moveForm.elements.namedItem('measure').value='all-models';
}
function modelMatch(name,search){
 const letters=[...name.toLowerCase().matchAll(/[a-z0-9]/g)];
 const value=letters.map(letter=>letter[0]).join(''), start=value.indexOf(search);
 if(start>=0) return {score:start===0 ? 0 : 1,marks:letters.slice(start,start+search.length).map(letter=>letter.index)};
 const marks=[];
 for(const letter of letters) if(letter[0]===search[marks.length]) marks.push(letter.index);
 return {score:marks.length===search.length ? 2 : Infinity,marks};
}
function pilotModels(query='',onlyFamily=''){
 const models=new Map();
 for(const value of moveEndpoint.profiles){
  const [family,wire,effort]=value.split(':');
  if(onlyFamily && family!==onlyFamily) continue;
  const label=profileModelLabel(family,wire,pilotEntry.live);
  const key=family+':'+label;
  if(!models.has(key)) models.set(key,{family,label,words:new Map()});
  const model=models.get(key);
  if(!model.words.has(wire)) model.words.set(wire,[]);
  model.words.get(wire).push(effort);
 }
 const search=query.toLowerCase().replace(/[^a-z0-9]/g,'');
 const results=[];
 for(const model of models.values()){
  const match=modelMatch(model.label,search);
  const score=Math.min(match.score,...[...model.words.keys()].map(wire=>modelMatch(wire,search).score));
  if(Number.isFinite(score)) results.push({...model,score,marks:Number.isFinite(match.score) ? match.marks : []});
 }
 return results.sort((a,b)=>a.score-b.score || a.label.localeCompare(b.label));
}
function closeModelOptions(){
 modelOptions.hidden=true;pilotModel.setAttribute('aria-expanded','false');
 pilotModel.removeAttribute('aria-activedescendant');
 pilotModel.value=pilotModel.defaultValue;
}
function selectPilotModel(wire,effort=pilotEffort.value,useFirst=false){
 const models=pilotModels('',pilotEntry.targetFamily);
 const model=models.find(model=>model.words.has(wire) || model.label===wire) ?? (useFirst ? models[0] : undefined);
 pilotFields.querySelector('[data-model-width]').replaceChildren(...pilotModels().map(({label})=>{
  const name=document.createElement('span');name.textContent=label;return name;
 }));
 pilotModelKey=model ? model.words.has(wire) ? wire : model.words.keys().next().value : '';
 pilotModel.defaultValue=model?.label ?? '';
 const efforts=model?.words.get(pilotModelKey) ?? [];
 pilotEffort.replaceChildren(...efforts.map(effort=>moveOption(effort,effort)));
 const picked=[effort,'high'].find(effort=>efforts.includes(effort));
 if(picked) pilotEffort.value=picked;
 pilotEffort.disabled=!efforts.length;
 closeModelOptions();
}
function selectPilotFamily(family){
 if(family===pilotEntry.targetFamily) return;
 pilotEntry.targetFamily=family;
 const [defaultFamily,model,effort]=(pilotEntry.role?.profile ?? '').split(':');
 const hasDefault=family===defaultFamily;
 selectPilotModel(hasDefault ? model : '',hasDefault ? effort : '',true);
}
function showModelOptions(query){
 modelMatches=pilotModels(query);
 modelOptions.replaceChildren(...modelMatches.map(({label,marks},index)=>{
  const item=document.createElement('li');
  item.id='move-model-option-'+index;item.dataset.index=index;
  item.setAttribute('role','option');item.setAttribute('aria-selected','false');
  let start=0;
  for(let i=0;i<marks.length;i++){
   const first=marks[i];
   while(marks[i+1]===marks[i]+1) i++;
   const end=marks[i]+1, mark=document.createElement('mark');
   mark.textContent=label.slice(first,end);
   item.append(label.slice(start,first),mark);start=end;
  }
  item.append(label.slice(start));
  return item;
 }));
 modelOptions.hidden=!modelMatches.length;
 pilotModel.setAttribute('aria-expanded',String(!modelOptions.hidden));
 pilotModel.removeAttribute('aria-activedescendant');
 modelIndex=-1;
 if(query && modelMatches.length) setActiveModelOption(0);
}
function setActiveModelOption(index){
 modelIndex=index;
 for(const row of modelOptions.children) row.setAttribute('aria-selected',String(Number(row.dataset.index)===modelIndex));
 const active=modelOptions.children[modelIndex];
 pilotModel.setAttribute('aria-activedescendant',active.id);
 active.scrollIntoView({block:'nearest'});
}
function chooseModelOption(index){
 const model=modelMatches[index];
 if(!model) return;
 const {member,role,family,targetFamily}=pilotEntry;
 // A live member keeps its account in its own program, and starts from the role account in the other program.
 pilotEntry.account=member?.live && model.family!==targetFamily ?
  model.family===family ? '' : roleAccount(role.group,model.family) :
  moveChoices.querySelector(':checked:not(:disabled)')?.value;
 pilotEntry.targetFamily=model.family;
 pilotEntry.profileEdited=true;
 selectPilotModel(model.label);
 refreshPilotMove();
}
function selectedPilotProfile(){
 return pilotModelKey && pilotEffort.value ? [pilotEntry.targetFamily,pilotModelKey,pilotEffort.value].join(':') : '';
}
function keepsPilotProfile(profile){
 return Boolean(profile) && profileDisplay(profile).join(':')===profileDisplay(pilotEntry.profile).join(':');
}
function pilotTargetProfile(){
 const profile=selectedPilotProfile();
 if(pilotEntry.liveRole) return profile;
 return pilotEntry.profileEdited && !keepsPilotProfile(profile) ? profile : '';
}
function roleAccountMove({scope,target}){
 return scope.role && target.account && !target.profile;
}
function unchangedRoleAccount(preview){
 return roleAccountMove(preview) && preview.members.length>0 &&
  preview.members.every(member=>member.eligible && member.actual_account===preview.target.account);
}
// The server and the form use different orders for target fields.
function moveRequestKey(scope,target,timing='now'){
 return JSON.stringify([scope,Object.entries(target).sort(),timing]);
}
function pilotSelection(){
 const {entry,scope,member,profileMembers,role}=pilotEntry;
 const target={};
 const selected=moveChoices.querySelector(':checked:not(:disabled)')?.value;
 if(entry==='remove') target.remove_override=true;
 else{
  const account=selected==='' ? member?.account : selected;
  const profile=pilotTargetProfile();
  if(profile) target.profile=profile;
  // The controller selects the account-only role members from their live profiles.
  const roleAccountOnly=scope.role && role.group && !target.profile;
  if(!pilotEntry.nextJob && account &&
     (target.profile || roleAccountOnly || profileMembers.some(member=>member.account!==account))) target.account=account;
 }
 const validProfile=!pilotEntry.profileEdited || Boolean(selectedPilotProfile());
 let reason='';
 if(!validProfile) reason=pilotModelKey ? 'Select an effort.' : 'Select a model.';
 else if(target.profile && !pilotEntry.nextJob && !target.account)
  reason=pilotEntry.capacityReason || 'Choose an account that can run this model.';
 else if(liveWorker(member) && pilotEntry.targetFamily==='codex' && selected===undefined)
  reason=pilotEntry.capacityReason || 'Select an account.';
 const timing=pilotEntry.timing;
 return {scope,target,key:moveRequestKey(scope,target,timing),
  ready:entry==='remove' || !reason,reason,
  unchanged:pilotEntry.liveRole ? !pilotEntry.profileEdited && (!target.account || target.account===pilotEntry.currentAccount) :
   !Object.keys(target).length && !reason};
}
function renderPilotMembers(rows,label){
 movePreviewCount.textContent=label;
 movePreviewRows.replaceChildren(...rows.map(member=>{
  const row=document.createElement('li');
  row.textContent=member.name;row.dataset.moveMemberId=member.id;
  return row;
 }),...pilotLiveMemberRows());
 movePreview.hidden=false;
 movePreviewRows.scrollTop=0;
 updateMoveScrollCue();
}
function pilotLiveMemberRows(){
 if(!pilotEntry.scope.role || pilotEntry.member || pilotEntry.scope.profile_key) return [];
 const source=view.querySelector('[data-pilot-live-members]');
 const names=source ? JSON.parse(source.dataset.pilotLiveMembers)[pilotEntry.scope.role] ?? [] : [];
 return names.map(name=>{
  const row=document.createElement('li');
  row.className='next-muted';row.dataset.moveLiveMember='';
  row.textContent=name+' · live member';
  return row;
 });
}
function liveWorker(member){
 return Boolean(member?.live) && member.group==='workers';
}
function showMoveNote(selector,message=''){
 const note=moveForm.querySelector(selector);
 note.textContent=message;note.hidden=!message;
}
function showPilotReset(){
 const label=pilotSelection().target.account ?? '';
 const target=moveTargets.find(([name])=>name===label);
 const resets=JSON.parse(view.querySelector('[data-profile-resets]').dataset.profileResets);
 const [reset,text]=resets[label] ?? [];
 moveReset.dataset.reset=reset ?? '';
 showMoveReset(label || 'the selected account',target?.[2] ?? '',text ?? '');
}
function pilotStartAccount(choices,ready,profile,canRun){
 const {member,currentAccount,family,targetFamily}=pilotEntry;
 if(targetFamily!==family) return;
 if(member) return liveWorker(member) && family==='codex' || !choices.some(([label])=>label===currentAccount && canRun(label)) ?
  '' : currentAccount;
 return currentAccount || (!profile ? ready.find(choice=>choice.picked)?.label : undefined);
}
function refreshPilotMove(){
 if(!pilotEntry || moveSaving) return;
 const {entry,scope,account,member,live,role,family,targetFamily,nextJob}=pilotEntry;
 if(keepsPilotProfile(selectedPilotProfile())) pilotEntry.profileEdited=false;
 const profile=pilotTargetProfile();
 const groupTiming=Boolean(moveAccountButton && (family==='claude' && targetFamily==='claude' || role.role==='worker') &&
  !profile);
 if(groupTiming){
  if(!pilotEntry.groupTiming){
   movePreviewRequest++;moveDraft=null;movePending=null;
   showAccountMove();
   const members=moveEndpoint.members.filter(member=>
    !member.live && (scope.role==='worker' ? member.group==='workers' : member.role===scope.role) && member.family===targetFamily);
   renderPilotMembers(members,members.length+' '+(members.length===1 ? 'test member' : 'test members'));
  }
  pilotEntry.groupTiming=true;
  return;
 }
 if(pilotEntry.groupTiming){
  pilotEntry.groupDraft={
   when:moveWhen.querySelector('[name=when]:checked')?.value,
   percent:movePercent.value,
   measure:moveForm.elements.namedItem('measure').value,
  };
  pilotEntry.groupTiming=false;
  moveWhenChoice('now').checked=true;
 }
 moveTargets=pilotMoveTargets().filter(([label])=>!live || pilotAccountFamily(label)===targetFamily);
 if(!liveWorker(member)) moveWhen.hidden=nextJob;
 moveWhen.disabled=false;
 const showTiming=!member?.live && !nextJob && entry!=='remove' && Boolean(profile);
 if(!showTiming) moveWhenChoice('now').checked=true;
 pilotEntry.timing=moveWhen.querySelector('[name=when]:checked')?.value ?? 'now';
 moveReset.closest('label').hidden=moveReset.disabled=!showTiming;
 moveWhen.querySelector('[data-move-reset-reason]').hidden=true;
 moveWhenChoice('percent').disabled=!showTiming;
 moveWhenChoice('percent').closest('.move-percent').hidden=!showTiming;
 const sourceAccount=member ? member.account : roleAccount(role.group,family);
 const fableMeasure=moveWhen.querySelector('input[name=measure][value=fable]');
 fableMeasure.closest('label').hidden=fableMeasure.disabled=!sourceAccount?.startsWith('claude');
 if(fableMeasure.disabled) moveForm.elements.namedItem('measure').value='all-models';
 const source=moveWhen.querySelector('[data-move-source]');
 source.textContent=sourceAccount || 'The current account';
 source.style.color=moveTargets.find(([label])=>label===sourceAccount)?.[2] ?? '';
 const ready=moveEndpoint.capacity[targetFamily+':'+pilotModelKey] ?? [];
 const compatible=new Set(ready.map(choice=>choice.label));
 const scheduled=pilotEntry.timing!=='now';
 const worker=liveWorker(member) && targetFamily==='codex';
 if(worker) moveTargets=workerChoices(member,moveTargets,ready);
 // The empty label keeps the current account.
 const canRun=label=>{
  const target=label || member?.account;
  if(member?.live) return !pilotModelKey || (!label && !profile) || compatible.has(target);
  return !profile || (scheduled ? pilotAccountFamily(target)===targetFamily : compatible.has(target));
 };
 const choices=entry==='remove' || nextJob ? [] : moveTargets;
 const selected=account ?? pilotStartAccount(choices,ready,profile,canRun);
 const field=moveChoices.closest('fieldset');
 const fable=choices.some(choice=>choice[4]);
 moveDialog.toggleAttribute('data-profile-fable',fable);
 field.hidden=entry==='remove' || nextJob;field.disabled=field.hidden;
 const options=member && !worker && !field.hidden && (!live || targetFamily===family) ? [...choices,['','','','default']] : choices;
 moveChoices.replaceChildren(...options.map(choice=>{
  const label=choice[0], option=moveChoice(choice,selected,!canRun(label));
  if(!label) option.lastChild.textContent='Keep current account';
  return option;
 }));
 pilotEntry.capacityReason=field.hidden ? '' : !options.length ? 'No target account is available.' :
  (profile || member?.live) && !options.some(([label])=>canRun(label || member?.account)) ?
   moveEndpoint.capacity_error || 'No account has capacity for this model.' : '';
 showPilotReset();
 if(profile && !moveChoices.querySelector(':checked')) pilotEntry.account=undefined;
 void previewMove();
}

function profileWhen(target){
 if(!target.profile || pilotEntry.nextJob) return null;
 const when=moveWhen.querySelector('[name=when]:checked')?.value;
 if(when==='reset') return {reset:moveReset.dataset.reset};
 if(when==='percent') return {source:moveWhen.querySelector('[data-move-source]').textContent,
  percent:movePercent.valueAsNumber,measure:moveForm.elements.namedItem('measure').value};
 return null;
}
function moveWhenFault(when){
 if(when?.reset==='') return 'The account has no known reset time.';
 if(when?.source && (!movePercent.validity.valid || !/^(claude|codex)[1-9][0-9]*$/.test(when.source)))
  return 'Select a source account and a percent from 0 to 100.';
 return '';
}
// A complete choice can be saved before its preview comes.
function showMoveBeforePreview({target}){
 const fault=moveWhenFault(profileWhen(target));
 moveHint.removeAttribute('title');
 moveHint.textContent=fault || (target.remove_override ? 'Save removes the override.' : '');
 moveSubmit.disabled=Boolean(fault);
}

// The start is the change_start of the preview. Without a start, the window promises no time.
function showWorkerStart(start=''){
 const member=pilotEntry.member;
 if(!liveWorker(member)) return;
 moveWhen.hidden=start!=='now';
 showMoveNote('[data-move-task-note]',start==='next task' ? member.name+' has no task now. Save makes the change, and its next task starts with it.' : '');
}
function sessionCount(count){return count+(count===1 ? ' session' : ' sessions');}
function restartCount(count){return sessionCount(count)+(count===1 ? ' restarts' : ' restart');}
function saveUnavailable(reason,fallback){
 const full=typeof reason==='string' ? reason : reason.reason || fallback;
 const short=reason.short_reason || full;
 moveHint.textContent='Save is not available. '+short;
 if(short!==full) moveHint.title=full;
 else moveHint.removeAttribute('title');
}
function describePilotMove(preview){
 const {members,target}=preview, destination=members[0];
 const eligible=members.filter(member=>member.eligible).length;
 const rows=members.filter(member=>!member.member_id.startsWith('role:') && !member.next_job);
 const refused=rows.filter(member=>!member.eligible).length;
 const name=pilotEntry.member?.name ?? pilotEntry.role.name;
 const subject=pilotEntry.member ? name : rows.length+' '+name;
 const account=target.account;
 const profile=profileDisplay(destination?.desired_profile ?? '').join(' · ');
 const startsNow=!liveWorker(pilotEntry.member) || destination?.change_start==='now';
 showWorkerStart(destination?.eligible ? destination.change_start : '');
 moveHint.removeAttribute('title');
 const noChange=unchangedRoleAccount(preview);
 const when=profileWhen(target);
 const measure=when?.measure==='fable' ? 'Fable' : 'all models';
 const timing=when?.reset ? ' when '+account+' resets' :
  when?.source ? ' when '+when.source+' has '+when.percent+'% left of '+measure :
  startsNow && target.profile && !pilotEntry.nextJob ? ' now' : '';
 const invalid=moveWhenFault(when);
 if(noChange) moveHint.textContent='There are no changes to save.';
 else if(members.length===1 && !eligible){
  const member=destination.member_id.startsWith('role:') ? name : moveMemberName(destination);
  saveUnavailable(destination,member+' cannot move.');
 }
 else if(refused) moveHint.textContent='Save is not available, because '+refused+(refused===1 ? ' member' : ' members')+' cannot move.';
 else if(!eligible) moveHint.textContent=destination?.reason || 'No member can move.';
 else if(eligible!==members.length) saveUnavailable(members.find(member=>!member.eligible),'Some members cannot move.');
 else if(invalid) moveHint.textContent=invalid;
 else if(pilotEntry.liveRole) moveHint.textContent='Save sets '+name+' to '+profileDisplay(target.profile).slice(1).join(' · ')+
  (rows.length ? ' and restarts '+sessionCount(rows.length) : '')+' on '+account+timing+'.'+
  (pilotEntry.role.group==='workers' && preview.actual_account!==undefined && account!==preview.actual_account ?
   ' The account changes for all four worker rows.' : '');
 else if(account && !target.profile) moveHint.textContent='Save moves '+subject+' to '+account+(startsNow ? ' now.' : '.');
 else{
  const action=target.remove_override ? 'Save removes the override for '+name+' and uses ' :
   rows.length ? 'Save moves '+subject+' to ' : 'Save sets '+name+' to ';
  moveHint.textContent=action+[profile,account].filter(Boolean).join(' · ')+timing+'.';
 }
 moveSubmit.disabled=!noChange && (!eligible || eligible!==members.length || Boolean(invalid));
}
function moveProfileSource(source){
 if(!source) return '';
 if(source.endsWith('.model')) source=source.slice(0,-6);
 const defaults={producer:'Producer default',unit:'Unit director default',
  showrunner:'Showrunner default',worker:'Worker default','worker.impl':'Implementer default',
  'worker.test':'Tester default','worker.fix':'Repair worker default','worker.review':'Reviewer default',
  designer:'Designer default',reviewer:'Reviewer default',design_reviewer:'Reviewer default',
  'worker.implement':'Implementer default','roles.designer':'Designer default',
  'roles.reviewer':'Reviewer default','roles.design_reviewer':'Reviewer default'};
 if(Object.hasOwn(defaults,source)) return defaults[source];
 return /^(producer|showrunner|unit|worker)\./.test(source) ? 'Member override' : 'Role default';
}
function moveMemberName(member){
 return moveEndpoint.members.find(row=>row.id===member.member_id && row.live)?.name ?? member.name;
}
function moveMemberRow(member){
 const row=document.createElement('li'), title=document.createElement('strong');
 row.dataset.moveMemberId=member.member_id;
 title.textContent=moveMemberName(member);
 const refused=!member.eligible;
 row.append(title);
 if(refused){
  const status=document.createElement('span');
  status.textContent=' · '+['Cannot move',member.reason].filter(Boolean).join(': ');
  row.append(status);
 }
 const values=document.createElement('div');
 values.className='move-row-values';
 const compact=pilotEntry.live;
 const programs=new Set([member.actual_profile,member.desired_profile].filter(Boolean).map(profile=>profile.split(':')[0]));
 const line=(profile,account)=>profileLine(profile,account,compact,programs.size>1);
 for(const [label,value] of [
  ['Current',line(member.actual_profile,member.actual_account)],
  [member.next_job ? 'Next job' : 'Destination',line(member.desired_profile,member.desired_account)],
  ['Source',moveProfileSource(member.source)],['Reason',refused ? '' : member.reason],
 ]){
  if(value===undefined || value===null || value==='') continue;
  const detail=document.createElement('p');
  detail.textContent=label+' · '+value;
  values.append(detail);
 }
 row.append(values);
 return row;
}
// Each request reads fresh data. Only an open move keeps its preview.
function requestMovePreview({scope,target,key}){
 const open=moveRequests.get(key);
 if(open) return {...open,reply:Promise.resolve(open)};
 const prefix=pilotEntry.timing==='now' ? '' : 'timed-';
 const request_id=prefix+Array.from(crypto.getRandomValues(new Uint8Array(16)),
  byte=>byte.toString(16).padStart(2,'0')).join('');
 const request={key,scope,target,request_id};
 return {...request,reply:moveEndpoint.preview_move({scope,target,request_id}).then(({preview_id,members,actual_account})=>
  ({...request,preview_id,members,actual_account}))};
}
function clearSessionPreview(label){
 pilotEntry.hasSessionPreview=false;
 movePreviewRows.replaceChildren();
 movePreviewCount.textContent=label;
 updateMoveScrollCue();
}
async function previewMove(){
 if(!pilotEntry || moveSaving) return;
 moveHint.classList.remove('error');moveHint.removeAttribute('title');
 const sequence=++movePreviewRequest;
 const selection=pilotSelection();
 const {profileMembers,scope,liveRole,sessions,capacityReason,nextJob}=pilotEntry;
 const capacityInHint=!selection.unchanged && !selection.ready && selection.reason===capacityReason;
 showMoveNote('[data-move-capacity-note]',capacityInHint ? '' : capacityReason);
 moveDraft=null;movePending=null;moveError.hidden=true;
 if(selection.unchanged || !selection.ready) showWorkerStart();
 if(sessions){
  if(selection.unchanged) clearSessionPreview(restartCount(0));
  else if(!selection.ready || !pilotEntry.hasSessionPreview) clearSessionPreview('');
  movePreview.hidden=false;
 }else if(!liveRole || selection.unchanged || !selection.ready) movePreview.hidden=true;
 if(!liveRole && !nextJob && !roleAccountMove(selection)){
  const count=profileMembers.length;
  renderPilotMembers(profileMembers,count+' '+(count===1 ? 'member moves' : 'members move'));
 }
 if(selection.unchanged){
  moveHint.textContent='There are no changes to save.';
  moveSubmit.disabled=false;positionMoveDialog();return;
 }
 if(!selection.ready){
  moveSubmit.disabled=true;
  saveUnavailable(selection.reason);
  positionMoveDialog();return;
 }
 const {target}=selection;
 movePending=requestMovePreview(selection);
 showMoveBeforePreview(selection);
 try{
  const preview=await movePending.reply;
  if(sequence!==movePreviewRequest) return;
  moveDraft=preview;
  const {members}=preview;
  const eligible=members.filter(member=>member.eligible).length;
  if(sessions) pilotEntry.hasSessionPreview=true;
  const rows=members.filter(member=>!member.member_id.startsWith('role:') && !member.next_job);
  const accountChange=target.account && !target.profile;
  movePreviewCount.textContent=eligible===members.length ? liveRole ? restartCount(rows.length) :
    rows.length+' '+(rows.length===1 ? 'member moves' : 'members move') :
   eligible+' of '+members.length+' members can move';
  movePreviewRows.replaceChildren(...rows.map(member=>{
   if(!member.eligible) return moveMemberRow(member);
   const row=document.createElement('li');
   row.textContent=moveMemberName(member);row.dataset.moveMemberId=member.member_id;
   if(accountChange){
    const profile=document.createElement('p');
    profile.textContent='Keeps '+profileDisplay(member.desired_profile).join(' · ');
    row.append(profile);
   }
   return row;
  }),...pilotLiveMemberRows());
  describePilotMove(preview);
  if(pilotEntry.scope.profile_key){
   movePreviewCount.textContent='Next job';
   movePreviewRows.replaceChildren(...members.map(member=>moveMemberRow(member)));
  }
  movePreview.hidden=nextJob ? !scope.profile_key : liveRole && !sessions && !rows.length;
  movePreviewRows.scrollTop=0;
 }catch(error){
  if(sequence!==movePreviewRequest) return;
  // The server refused this choice. After a different failure, Save asks one more time.
  movePending=null;moveSubmit.disabled=error instanceof PageSaveRefusal;
  showWorkerStart();
  if(sessions) clearSessionPreview('');
  else if(liveRole) movePreview.hidden=true;
  const message=error.message || 'The preview could not be read.';
  if(moveSubmit.disabled) saveUnavailable(error,message);
  else{
   moveError.textContent=message;
   moveError.hidden=false;
  }
 }
 positionMoveDialog();
 updateMoveScrollCue();
}
function receiptState(member){
 if(member.state==='saved') return 'saved';
 const proof=member.proof;
 if(member.state==='proved' && proof && member.desired_profile && member.desired_account &&
    member.revision!=null && proof.profile===member.desired_profile &&
    proof.account===member.desired_account && proof.revision===member.revision) return 'proved';
 return member.state==='failed' ? 'failed' : 'pending';
}
function moveStateTone(state){
 return state==='failed' ? 'error' : ['pending','moving','removing','saving'].includes(state) ? 'warning' : '';
}
function readMoveReceipts(){
 if(!moveDataReading){
  const version=moveDataVersion;
  moveDataReading=refreshMoveReceipts(version).finally(()=>{
   if(version===moveDataVersion) moveDataReading=null;
  });
 }
 return moveDataReading;
}
function renderQueuedProfiles(){
 const section=view.querySelector('[data-queued-profiles]');
 if(!section) return;
 const entries=moveEndpoint.queued_profiles;
 section.hidden=!entries.length;
 const rows=entries.map(entry=>{
  const row=document.createElement('li'), cancel=document.createElement('button');
  const role=moveEndpoint.roles.find(role=>role.role===entry.role);
  const member=moveEndpoint.members.find(member=>member.id===entry.member);
  const name=member?.name ?? role?.name ?? 'workers';
  const profile=profileDisplay([entry.family,entry.model,entry.effort].join(':'),role?.live).join(' · ');
  const {source,percent,measure}=entry.when;
  const timing=entry.when.reset ? ' when '+entry.to+' resets' :
   ' when '+source+' has '+percent+'% left of '+(measure==='fable' ? 'Fable' : 'all models');
  row.textContent=name+' → '+profile+' · '+entry.to+timing+' ';
  if(entry.outcome==='refused') row.append(entry.reason || 'Move refused.');
  else{
   if(entry.reason) row.append(entry.reason+' ');
   if(entry.started){
    if(!entry.reason) row.append('Move started.');
   }else{
    cancel.type='button';cancel.textContent='Cancel move';cancel.dataset.cancelProfileNext=entry.cancel_id ?? entry.id;
    row.append(cancel);
    row.hidden=cancelingMoves.has(cancel.dataset.cancelProfileNext);
   }
  }
  return row;
 });
 section.querySelector('[data-queued-profile-rows]').replaceChildren(...rows);
}
document.addEventListener('click',async event=>{
 const button=event.target instanceof Element ? event.target.closest('[data-cancel-profile-next]') : null;
 if(!button || button.disabled || button.closest('[hidden]')) return;
 const error=view.querySelector('[data-queued-profile-error]'), id=button.dataset.cancelProfileNext;
 const back=leaveAtPress(button,button.closest('li'));
 cancelingMoves.add(id);error.hidden=true;
 try{
  await requestMove('cancel-profile-next',{request_id:id});
  await readMoveReceipts();
 }catch(failure){
  cancelingMoves.delete(id);back();renderQueuedProfiles();
  showAccountFailure(view.querySelector('[data-queued-profile-error]'),'Accounts',failure);
 }finally{
  cancelingMoves.delete(id);
 }
});
async function refreshMoveReceipts(version){
 try{
  const response=await fetch(location.pathname+'?view=move-data',{cache:'no-store',signal:pageRequestSignal()});
  if(!response.ok) throw new Error(moveReadFailure);
  const {members,accounts,profiles,receipts,roles,model_labels,capacity,capacity_error,
   queued_profiles,moves=[],role_history}=await response.json();
  if(version!==moveDataVersion || moveButton || moveSaving) return;
  const period=movePeriod();
  Object.assign(moveEndpoint,{members,accounts,profiles,roles,model_labels,capacity,capacity_error,
   queued_profiles:queued_profiles ?? [],moves,receipts,ready:true,readFailed:false});
  if(role_history!==undefined){
   const log=document.querySelector('[data-role-history] [data-earlier-moves]');
   showActionFailure(document.getElementById('role-moves-read-failure'));
   if(log && !log.parentElement.clearing && log.serverText!==role_history){
    const restore=log.contains(document.activeElement) ? keepMoveFocus() : null;
    log.innerHTML=log.serverText=role_history;
    const pending=log.querySelectorAll('[data-move-state="pending"]').length;
    markMoves('[data-page-action="accounts-role-moves"]','Role moves',pending,'pending');
    restore?.();
   }
  }
  for(const receipt of receipts){
   // A live role reads a new preview each time. The server continues the open move, or starts a move if the default changed.
   if(receipt.state==='pending' && receipt.scope && receipt.target &&
      !roles.some(role=>role.live && role.role===receipt.scope.role)){
    const key=moveRequestKey(receipt.scope,receipt.target);
    const previous=moveRequests.get(key);
    const same=previous?.request_id===receipt.request_id && previous.preview_id===receipt.preview_id;
    const members=same ? previous.members.filter(member=>member.member_id!==receipt.member_id) : [];
    moveRequests.set(key,{key,scope:receipt.scope,target:receipt.target,request_id:receipt.request_id,
     preview_id:receipt.preview_id,members:[...members,receipt],accepted:true});
   }
  }
  for(const [key,move] of pressedMoves){
   if(!move.answered) continue;
   const known=[...moves,...receipts].some(({request_id})=>request_id===move.request_id) ||
    move.when && moveEndpoint.queued_profiles.some(({id})=>id===move.request_id);
   if(known || move.state==='moving') pressedMoves.delete(key);
   else if(moves.some(other=>other.state==='moving' && moveScopeKey(other.scope)===key) ||
    (move.row ??= moveRowValues(move.scope))!==moveRowValues(move.scope)) pressedMoves.delete(key);
  }
  if(movePeriod()!==period) updates.restart();
 }catch(error){
  if(error.name==='AbortError' || version!==moveDataVersion) return;
  moveEndpoint.readFailed=true;
  showActionFailure(document.getElementById('role-moves-read-failure'),moveReadFailure);
  const log=document.querySelector('[data-role-history] [data-earlier-moves]');
  if(log && log.serverText===undefined) log.textContent='';
  showProfileReadStatus();
  return;
 }
 for(const [key,draft] of moveRequests){
  const receipts=moveEndpoint.receipts.filter(member=>member.request_id===draft.request_id);
  if(draft.accepted && receipts.length && !receipts.some(receipt=>receiptState(receipt)==='pending')) moveRequests.delete(key);
 }
 renderMemberProfiles();
 renderQueuedProfiles();
}
function moveSessions(liveRole,role){
 return liveRole ? moveEndpoint.members.filter(member=>member.live && member.group===role.group && !member.override) : [];
}
// The window opens with room for the sessions and the times that a choice can add, so its height stays the same.
function fixMoveHeight(){
 moveDialog.style.height='';
 if(!pilotEntry) return;
 const {nextJob,member,liveRole,entry}=pilotEntry;
 const added=[...(liveRole || (nextJob && !member) ? [] : [movePreview]),
  ...(member?.live || nextJob || entry==='remove' ? [] :
   [moveReset.closest('label'),moveWhenChoice('percent').closest('.move-percent')])].filter(part=>part.hidden);
 const measureRow=added.includes(movePreview);
 const rows=measureRow ? [...movePreviewRows.children] : [];
 if(measureRow){
  const row=document.createElement('li');row.textContent=pilotEntry.role.name;
  movePreviewRows.replaceChildren(row);
 }
 const text=movePreviewCount.textContent;
 if(!liveRole) movePreviewCount.textContent='0';
 for(const part of added) part.hidden=false;
 const height=moveDialog.offsetHeight;
 for(const part of added) part.hidden=true;
 if(!liveRole) movePreviewCount.textContent=text;
 if(measureRow) movePreviewRows.replaceChildren(...rows);
 moveDialog.style.height=height+'px';
}
function positionMoveDialog(){
 if(!moveDialog.open) return;
 if(pilotEntry || movePreview.hidden===false){
  moveDialog.style.left='';moveDialog.style.top='';
  return;
 }
 const box=moveButton.getBoundingClientRect(), size=moveDialog.getBoundingClientRect();
 moveDialog.style.left=Math.max(8,Math.min(box.left,innerWidth-size.width-8))+'px';
 const below=box.bottom+4, above=box.top-size.height-4, bottomEdge=innerHeight-size.height-8;
 const top=below<=bottomEdge ? below : above>=8 ? above : Math.max(8,bottomEdge);
 moveDialog.style.top=top+'px';
}
function pilotRoleForGroup(group){
 if(!moveEndpoint.ready || !group) return;
 if(group==='workers'){
  const profile=moveEndpoint.roles.find(role=>role.role==='impl' && role.editable)?.profile;
  if(profile)
   return {role:'worker',group,name:'workers',profile};
  return;
 }
 const roles=moveEndpoint.roles.filter(role=>role.group===group);
 if(roles.length!==1) return;
 const [role]=roles;
 if(role.editable) return role;
}
function isPilotNext(button){
 return button.hasAttribute('data-next-button') &&
  view.querySelector('[data-move-targets]')?.dataset.pilotNextGroups?.split(' ').includes(button.dataset.moveGroup);
}
function pilotMoveTargets(){
 return JSON.parse(view.querySelector('[data-move-targets]').dataset.scheduledTargets);
}
function showAccountMove(){
 const card=view.querySelector('[data-move-targets]');
 const {moveAccount:account,moveGroup:group,nextTarget:target,moveDefaultMeasure}=moveAccountButton.dataset;
 const settings=JSON.parse(card.dataset.nextSettings), unavailable=settings===null;
 moveRefusals=unavailable ? null : JSON.parse(card.dataset.moveRefusals);
 const targets=pilotEntry ? pilotMoveTargets() :
  JSON.parse(group==='workers' ? card.dataset.workersTargets : card.dataset.moveTargets);
 const [percent,measure,reset,resetText,defaultTarget]=settings?.[group] ??
  [card.dataset.movePercent,moveDefaultMeasure ?? 'all-models','',''];
 const legacy=group==='workers' && target==='claude';
 const selectedTarget=legacy ? defaultTarget || undefined : target ?? '';
 const draft=pilotEntry?.groupDraft;
 const color=targets.find(([label])=>label===account)?.[2];
 const choices=targets.filter(([label])=>label!==account || (legacy && label===selectedTarget));
 if(group!=='workers' && target && !choices.some(([label])=>label===target)) choices.push([target,'','','default','','default','','']);
 if(pilotEntry) moveDialog.setAttribute('data-profile-fable','');
 moveWhenChoice('percent').closest('.move-percent').hidden=false;
 moveWhenChoice('percent').disabled=false;
 movePercent.disabled=false;
 if(!pilotEntry){
  moveDialog.querySelector('#move-title').textContent='Next move of '+group;
  const current=moveForm.querySelector('[data-move-current]');
  current.hidden=false;
  current.replaceChildren('The '+group+' run on ',moveAccountName(account,color),' now.');
 }
 const source=moveForm.querySelector('[data-move-source]');
 source.textContent=account;source.style.color=color ?? '';
 moveChoices.replaceChildren();
 showMoveNote('[data-move-capacity-note]');
 for(const field of moveForm.querySelectorAll('fieldset:not([data-pilot-fields])')){
  field.hidden=unavailable;field.disabled=field.hidden;
 }
 moveWhen.querySelector('input[name=measure][value=all-models]').disabled=false;
 const fable=moveForm.querySelector('input[name=measure][value=fable]');
 fable.closest('label').hidden=fable.disabled=group==='workers';
 if(!unavailable){
  const chosen=pilotEntry?.account ?? selectedTarget;
  const rows=choices.map(choice=>moveChoice(choice,chosen));
  const current=pilotEntry && targets.find(([label])=>label===account);
  if(current && !choices.some(([label])=>label===account)){
   const row=moveChoice(current,chosen);
   row.querySelector('input').disabled=true;
   rows.unshift(row);
  }
  moveChoices.append(...rows,moveChoice(['','','','default'],chosen));
  movePercent.value=draft?.percent ?? percent;
  moveForm.elements.namedItem('measure').value=draft?.measure ?? measure;
  moveTargets=targets;moveSaved={target:selectedTarget ?? '',reset,resetText,percent};
 }
 moveError.hidden=true;
 moveWhenChoice('percent').checked=true;
 updateMoveWhen();
 if(draft){
  const when=draft.when && moveWhenChoice(draft.when);
  if(when && !when.disabled) when.checked=true;
 }else if(moveSaved.reset && moveReset.dataset.reset===moveSaved.reset) moveReset.checked=true;
 updateMoveHint();
}
function openMoveDialog(button){
 if(selected) close(true);
 closeQuota(false);
 const {moveGroup:group,moveProfileEntry:entry}=button.dataset;
 const accountRole=isPilotNext(button) ? pilotRoleForGroup(group) : undefined;
 moveAccountButton=entry ? null : button;
 if(entry==='role' && !button.hasAttribute('data-move-member-mark')){
  const role=moveEndpoint.roles.find(role=>role.role===group);
  if(role && pilotRoleForGroup(role.group)===role){
   moveAccountButton=[...view.querySelectorAll('[data-next-button]')]
    .find(next=>next.dataset.moveGroup===role.group && isPilotNext(next)) ?? null;
  }
 }
 moveButton=button;button.setAttribute('aria-expanded','true');
 moveDialog.removeAttribute('data-profile-mode');
 movePreview.removeAttribute('data-sessions');
 moveDialog.removeAttribute('data-profile-fable');
 movePreview.hidden=true;
 showMoveNote('[data-move-capacity-note]');showMoveNote('[data-move-task-note]');
 pilotFields.hidden=true;pilotFields.disabled=true;
 if(entry || accountRole){
  configurePilotMove(button,accountRole);
  showWorkerStart();
  refreshPilotMove();
 }else showAccountMove();
 moveDialog.showModal();fixMoveHeight();positionMoveDialog();
 const focus=pilotEntry ? (pilotFields.hidden ? moveCancel : pilotModel) :
  moveChoiceFocus() ?? moveCancel;
 focus.focus({preventScroll:true});
 updates.abandon();
}
function keepMoveFocus(){
 const focused=document.activeElement;
 if(focused?.matches('[data-clear-move]')){
  const dialog=focused.closest('dialog'), id=focused.dataset.clearMove;
  const selector=id.startsWith('role:all:') ? '[data-clear-move^="role:all:"]' : `[data-clear-move="${id}"]`;
  return ()=>(dialog.querySelector(selector) ?? dialog).focus({preventScroll:true});
 }
 if(focused?.matches('[data-role-toggle]')){
  return ()=>view.querySelector(`[data-role-toggle="${focused.dataset.roleToggle}"]`)?.focus({preventScroll:true});
 }
 if(focused?.matches('[data-move-profile-entry]')){
  return ()=>findProfileEntry(focused.dataset)?.focus({preventScroll:true});
 }
 if(focused?.matches('[data-move-running]')){
  const {moveEntry,dataset}=focused, scope=dataset.moveRunning;
  return ()=>(runningMove(scope) ?? (moveEntry.moveProfileEntry ? findProfileEntry(moveEntry) : workersNext()))
   ?.focus({preventScroll:true});
 }
 if(focused?.matches('[data-next-button]')){
  const group=focused.dataset.moveGroup;
  return ()=>[...view.querySelectorAll('[data-next-button]')].find(button=>button.dataset.moveGroup===group)
   ?.focus({preventScroll:true});
 }
 if(focused?.matches('[data-close-move-progress]')){
  return ()=>view.querySelector('[data-close-move-progress]')?.focus({preventScroll:true});
 }
 if(focused?.matches('[data-show-move-progress]')){
  return ()=>[...document.querySelectorAll('[data-show-move-progress]')].find(button=>
   button.dataset.showMoveProgress===focused.dataset.showMoveProgress)?.focus({preventScroll:true});
 }
 if(focused?.matches('[data-retry-move]')){
  const {retryMove,moveMember}=focused.dataset;
  return ()=>[...document.querySelectorAll('[data-retry-move]')].find(button=>button.dataset.retryMove===retryMove
    && button.dataset.moveMember===moveMember)?.focus({preventScroll:true});
 }
 if(focused?.matches('[data-move-details]>summary')){
  const key=focused.closest('[data-move-details]').dataset.moveDetails;
  const dialog=focused.closest('dialog');
  return ()=>[...(dialog ?? view).querySelectorAll('[data-move-details]')].find(node=>node.dataset.moveDetails===key)
    ?.querySelector('summary')?.focus({preventScroll:true});
 }
 return null;
}
async function retryMove(button){
 const form=new URLSearchParams({retry_move:button.dataset.retryMove,member:button.dataset.moveMember});
 const save={form};
 const failure=button.closest('dialog') ? document.getElementById('moves-clear-failure') : message;
 const {retryFailure,retryRefusals}=document.querySelector('main').dataset;
 const back=leaveAtPress(button);
 updates.abandon();
 pendingMoves.add(save);showActionFailure(failure);
 let saved=false;
 try{
  const response=await sendAccountAction('Move again',form);
  const result=await response.json();
  saved=response.ok && result?.state==='saved';
  if(saved) noteAccountSuccess('Accounts');
  else if(response.ok) throw new Error('The server did not confirm the retry.');
  else showAccountFailure(failure,'Accounts',new (result?.fault ? PageActionFault : PageSaveRefusal)(result?.reason),
   JSON.parse(retryRefusals).includes(result?.reason) ? result.reason : retryFailure);
 }catch(error){
  showAccountFailure(failure,'Accounts',error,retryFailure);
 }finally{
  if(!saved) back();
  pendingMoves.delete(save);updates.changed();
  if(!hold()) void updates.refresh(true);
 }
}
document.addEventListener('click',async event=>{
 const button=event.target instanceof Element ? event.target.closest('[data-credit-account]') : null;
 if(!button) return;
 const {creditAccount}=button.dataset, shown=button.getAttribute('aria-checked');
 const on=shown!=='true', switches=creditSwitches(creditAccount);
 // The switch stays usable during a save. Only the last press sets what it shows.
 const change=pendingCreditChanges.get(creditAccount) ?? {live:shown,press:0};
 const press=++change.press;
 pendingCreditChanges.set(creditAccount,change);
 for(const item of switches) item.setAttribute('aria-checked',String(on));
 showActionFailure(message);
 updates.abandon();
 let saved=false;
 try{
  const response=await heldFetch.setting(location.pathname,{method:'POST',
   headers:{'Content-Type':'application/x-www-form-urlencoded'},
   slot:'credit/'+creditAccount,replace:true,itemName:creditAccount,buttonName:'Credit use',
   body:new URLSearchParams({credit_account:creditAccount,credit_use:on ? 'on' : 'off'})});
  let result;
  try{result=await response.json();}catch{throw new Error('The server reply is unreadable.');}
  if(!response.ok){
   if(typeof result.credit_use==='boolean') change.live=String(result.credit_use);
   const reason=result.reason || 'Credit use could not be saved.';
   throw response.status<500 ? new PageSaveRefusal(reason) : new Error(reason);
  }
  if(result.replaced) return;
  change.live=String(on);
  saved=true;noteSaveSuccess('Accounts');
 }catch(error){
  if(press!==change.press) return;
  for(const item of switches) item.setAttribute('aria-checked',change.live);
  showSaveFailure(message,'Accounts',error,creditAccount+': '+pageSaveLine(error));
 }finally{
  if(press===change.press) pendingCreditChanges.delete(creditAccount);
  updates.changed();
  if(saved && !hold()) void updates.refresh(true);
 }
});
document.addEventListener('click',async event=>{
 const button=event.target instanceof Element ? event.target.closest('[data-read-logins]') : null;
 if(!button || loginReading) return;
 const focused=button===document.activeElement;
 const deadline=AbortSignal.timeout(Number(button.dataset.loginReadTimeoutMs));
 loginReading=true;
 const back=leaveAtPress(button);
 loginReadError='';
 showLoginReadError();
 updates.abandon();
 try{
  const response=await fetch(location.pathname,{method:'POST',signal:deadline,
   headers:{'Content-Type':'application/x-www-form-urlencoded'},
   body:new URLSearchParams({read_logins:'now'})});
  const result=await response.json();
  if(!response.ok) throw new Error(result.reason || 'The login dates could not be read.');
 }catch(error){
  loginReadError=deadline.aborted ? 'The read timed out. Try again.'
   : error.message || 'The login dates could not be read.';
  back();showLoginReadError();
 }finally{
  loginReading=false;
  if(focused && document.activeElement===document.body) button.focus({preventScroll:true});
  updates.changed();
  if(!loginReadError && !hold()) void updates.refresh(true);
 }
});
document.addEventListener('click',event=>{
 const button=event.target instanceof Element ? event.target.closest('[data-retry-move]') : null;
 if(!button || button.disabled || button.hidden) return;
 void retryMove(button);
});
document.addEventListener('click',async event=>{
 let button=event.target instanceof Element ? event.target.closest('[data-next-button],[data-move-profile-entry]') : null;
 if(!button || moveButton) return;
 // The profiles on the page are older than a move that the server did not confirm yet.
 const old=!moveEndpoint.ready || [...pressedMoves.values()].some(move=>move.state==='moving');
 if(old && (isPilotNext(button) || button.hasAttribute('data-move-profile-entry'))){
  await readMoveReceipts();
  if(!button.isConnected){
   const group=button.dataset.moveGroup;
   button=button.hasAttribute('data-next-button') ?
    [...view.querySelectorAll('[data-next-button]')].find(next=>next.dataset.moveGroup===group) : findProfileEntry(button.dataset);
  }
 }
 if(button && !moveButton){
  if(!moveEndpoint.ready && button.hasAttribute('data-move-profile-entry')){
   showActionFailure(message,moveReadFailure);
   return;
  }
  openMoveDialog(button);
  if(!moveEndpoint.ready && isPilotNext(button)){
   showActionFailure(moveError,moveReadFailure);
   positionMoveDialog();
  }
 }
});
document.addEventListener('keydown',event=>{
 const button=event.target instanceof Element ? event.target.closest('[data-next-button]') : null;
 if(!button || !['Enter',' '].includes(event.key)) return;
 event.preventDefault();button.click();
});
moveChoices.addEventListener('change',()=>{
 if(pilotEntry){
  const account=moveChoices.querySelector(':checked')?.value ?? '';
  pilotEntry.account=account;
  const family=account ? pilotAccountFamily(account) : pilotEntry.family;
  if(family && family!==pilotEntry.targetFamily){
   selectPilotFamily(family);
   pilotEntry.profileEdited=true;
   refreshPilotMove();
   [...moveChoices.querySelectorAll('input')].find(input=>input.value===account)?.focus({preventScroll:true});
   return;
  }
  if(!pilotEntry.groupTiming){
   showPilotReset();
   void previewMove();return;
  }
 }
 updateMoveWhen();
});
pilotEffort.addEventListener('change',()=>{
 pilotEntry.account=moveChoices.querySelector(':checked:not(:disabled)')?.value;
 pilotEntry.profileEdited=true;
 refreshPilotMove();
});
pilotModel.addEventListener('click',()=>showModelOptions(pilotModel.value===pilotModel.defaultValue ? '' : pilotModel.value));
pilotModel.addEventListener('blur',closeModelOptions);
pilotModel.addEventListener('input',()=>showModelOptions(pilotModel.value));
pilotModel.addEventListener('keydown',event=>{
 const editing=pilotModel.value!==pilotModel.defaultValue;
 if(event.key==='Escape' && (!modelOptions.hidden || editing)){
  event.preventDefault();event.stopPropagation();closeModelOptions();return;
 }
 if(event.key==='Enter' && (!modelOptions.hidden || editing)){
  event.preventDefault();
  if(!modelOptions.hidden) chooseModelOption(Math.max(0,modelIndex));
  return;
 }
 if(!['ArrowDown','ArrowUp'].includes(event.key)) return;
 event.preventDefault();
 if(modelOptions.hidden) showModelOptions(pilotModel.value===pilotModel.defaultValue ? '' : pilotModel.value);
 if(!modelMatches.length) return;
 const step=event.key==='ArrowDown' ? 1 : -1;
 const index=modelIndex===-1 && step<0 ? modelMatches.length-1 :
  (modelIndex+step+modelMatches.length)%modelMatches.length;
 setActiveModelOption(index);
});
modelOptions.addEventListener('mousedown',event=>event.preventDefault());
modelOptions.addEventListener('click',event=>{
 const choice=event.target.closest('[data-index]');
 if(choice) chooseModelOption(Number(choice.dataset.index));
});
for(const kind of ['input','change','click']){
 moveWhen.addEventListener(kind,event=>{
  if(moveSaving) return;
  if(event.target.closest('[data-move-percent-body]')) moveWhenChoice('percent').checked=true;
  if(!pilotEntry || pilotEntry.groupTiming) updateMoveHint();
  else if(moveWhen.querySelector('[name=when]:checked')?.value!==pilotEntry.timing) refreshPilotMove();
  else if(moveDraft) describePilotMove(moveDraft);
  else if(movePending) showMoveBeforePreview(movePending);
 });
}
moveCancel.addEventListener('click',closeMoveDialog);
moveDialog.addEventListener('cancel',event=>{event.preventDefault();closeMoveDialog();});
moveDialog.addEventListener('keydown',event=>{
 if(event.key==='Escape'){event.preventDefault();closeMoveDialog();return;}
 if(event.key!=='Tab') return;
 const choice=pilotEntry ? null : moveChoiceFocus();
 const stops=[...moveForm.querySelectorAll('input:not(:disabled),button:not(:disabled),select:not(:disabled),summary,[tabindex="0"]')]
  .filter(control=>!control.closest('[hidden]') && (control.type!=='radio' || control.checked || control===choice));
 if(!stops.length){event.preventDefault();return;}
 const at=stops.indexOf(document.activeElement), step=event.shiftKey ? -1 : 1;
 if(at<0 || at+step<0 || at+step===stops.length){
  event.preventDefault();stops[event.shiftKey ? stops.length-1 : 0].focus();
 }
});
// A dialog save closes the dialog at the press and keeps its draft. A failed save opens the dialog again.
function hideMoveDialog(){moveDialog.close();}
function showMoveDialogAgain(){
 if(moveButton && !moveDialog.open){moveDialog.showModal();positionMoveDialog();}
}
function showMoveFailure(now,busy,focus,reason){
 moveError.textContent=busy ? 'Another move is in progress. Try again when it ends.'
  : reason || (now ? 'The move did not start. Try again.' : 'The settings were not saved. Try again.');
 moveError.hidden=false;positionMoveDialog();focus.focus({preventScroll:true});
}
// The row changes at the press. The server does the move after its reply, and the page refresh reads the result.
async function startMove(request,when){
 const {scope,target,preview_id,request_id}=request;
 const move=pressMove({scope,target,when,request_id});
 moveDataReading=null;moveDataVersion++;
 closeMoveDialog();renderMemberProfiles();
 runningMove(moveScopeKey(scope))?.focus({preventScroll:true});
 await finishMove(move,preview_id ? applyMove(move,preview_id) : applyAfterPreview(move,request.reply));
}
function applyMove({scope,target,when,request_id},preview_id){
 return moveEndpoint.apply_move({scope,target,preview_id,request_id,...(when && {when})});
}
// After the window closes, the row shows any preview failure.
async function applyAfterPreview(move,reply){
 const key=moveScopeKey(move.scope);
 pendingMoves.add(move);
 try{
  const preview=await reply;
  if(unchangedRoleAccount(preview)){pressedMoves.delete(key);return;}
  const refused=preview.members.find(member=>!member.eligible);
  if(refused || !preview.members.length) throw Object.assign(new PageSaveRefusal(refused?.reason || 'No member can move.'),
   {short_reason:refused?.short_reason});
  return applyMove(move,preview.preview_id);
 }finally{pendingMoves.delete(move);updates.changed();}
}
function pressMove({scope,target,when,request_id}){
 const move={scope,target,when,request_id,state:'moving',reason:''};
 pressedMoves.set(moveScopeKey(scope),move);
 return move;
}
// An action can wait longer than the page that sent it. A new page shows a profile move until the server answers.
function showWaitingActions(){
 for(const entry of saveOutbox.active.values()){
  if(entry.path!==location.pathname || entry.final || !entry.keepRefusal) continue;
  showKeptAction(entry.body,saveOutbox.send(entry).then(response=>{
   if(!response.ok) showRefusedActions(entry.id);
   return response;
  }));
 }
}
// A different page can get the refusal of an action. This page then shows it one time.
function showRefusedActions(shown){
 for(const {id,body,response} of saveOutbox.takeRefusals(location.pathname)){
  if(id!==shown) showKeptAction(body,Promise.resolve(response));
 }
}
function showKeptAction(body,sent){
 const request=body.startsWith('{') ? JSON.parse(body) : {};
 if(request.scope) void finishMove(pressMove(request),sent.then(response=>moveReply('submit',response)));
 else void sent.then(pageSaveReply).catch(error=>{
  if(error instanceof PageSaveRefusal || error instanceof PageActionFault) showAccountFailure(message,'Accounts',error);
 }).finally(()=>{if(!hold()) void updates.refresh(true);});
}
async function finishMove(move,reply){
 try{
  await reply;
 }catch(error){
  move.state='failed';move.reason=error.message;move.short_reason=error.short_reason;
  void showAccountFailure(document.createElement('span'),'Accounts',error,moveFailureText(move));
 }
 move.answered=true;
 moveDataReading=null;moveDataVersion++;
 renderMemberProfiles();updates.restart();
 if(!hold()) void updates.refresh(true);
}
async function submitMoveDialog(){
 if(!moveButton || moveSaving || moveSubmit.disabled) return;
 if(pilotEntry && !pilotEntry.groupTiming){
  const selection=pilotSelection();
  if(selection.unchanged || selection.key===moveDraft?.key && unchangedRoleAccount(moveDraft)){
   closeMoveDialog();return;
  }
  const request=[moveDraft,movePending].find(request=>request?.key===selection.key) ?? requestMovePreview(selection);
  await startMove(request,profileWhen(selection.target));
  return;
 }
 const {moveGroup:group,nextTarget:savedTarget}=moveAccountButton.dataset;
 const {target,when,percent,measure}=Object.fromEntries(new FormData(moveForm));
 if(target===undefined) return;
 const now=Boolean(target) && when==='now';
 if(!target && !savedTarget){closeMoveDialog();return;}
 if(target && when==='percent' && !movePercent.validity.valid){
  showMoveFailure(false,false,movePercent);return;
 }
 if(group==='workers' && savedTarget==='claude' && when==='percent' &&
    target===moveSaved.target && Number(percent)===Number(moveSaved.percent)){
  closeMoveDialog();return;
 }
 const fields=!target ? {group,clear:'first'} : now ? {group,move_now:target}
  : when==='reset' ? {group,to:target,reset:moveReset.dataset.reset} : {group,to:target,percent,measure};
 moveSaving=true;moveError.hidden=true;moveForm.setAttribute('aria-busy','true');
 const focused=document.activeElement;
 const controls=[...moveForm.querySelectorAll('fieldset,button:not(:disabled)')];
 for(const control of controls) control.disabled=true;
 hideMoveDialog();
 let accepted=false;
 let busy=false;
 let capacityRefused=false;
 let reason='';
 let fault=null;
 try{
  const response=await sendAccountAction('Save',new URLSearchParams(fields));
  let result;
  try{result=await response.json();}catch{throw new Error('The server reply is unreadable.');}
  busy=now && response.status===409 && result?.state==='move-in-progress';
  accepted=response.ok && result?.state==='saved';
  if(!response.ok && typeof result?.reason==='string'){
   reason=result.reason;
   capacityRefused=now && result.state==='capacity-refused';
   if(capacityRefused) (moveRefusals[target] ??= {})[group]=result;
  }
  if(accepted) noteAccountSuccess('Accounts');
  else if(response.ok || result?.fault) fault=new Error(result?.reason || 'The server did not confirm the save.');
 }catch(error){
  // Use the action's message for a failed request.
  fault=error;
 }finally{
  for(const control of controls) control.disabled=false;
  updateMoveWhen();
  moveSaving=false;moveForm.removeAttribute('aria-busy');
  if(accepted){closeMoveDialog();void updates.refresh(true);}
  else if(capacityRefused){showMoveDialogAgain();moveWhenChoice('now').focus({preventScroll:true});}
  else{
   showMoveDialogAgain();
   showMoveFailure(now,busy,focused,reason);
   if(fault) showAccountFailure(moveError,'Accounts',fault,moveError.textContent);
  }
 }
}
moveForm.addEventListener('submit',event=>{event.preventDefault();void submitMoveDialog();});
function closeQuota(restoreFocus){
 if(!quotaButton) return;
 const button=quotaButton;
 quotaButton=null;quotaPanel.hidden=true;button.setAttribute('aria-expanded','false');
 if(restoreFocus) button.focus({preventScroll:true});
 updates.changed();
}
document.addEventListener('click',event=>{
 const button=event.target instanceof Element ? event.target.closest('[data-quota-account]') : null;
 if(!button) return;
 const wasOpen=button===quotaButton;
 closeQuota(false);
 if(wasOpen) return;
 quotaButton=button;
 button.setAttribute('aria-expanded','true');
 const [level,left]=button.getAttribute('aria-label').split(': ');
 quotaPanel.querySelector('#quota-title').textContent=button.dataset.quotaAccount+' has '+left;
 quotaPanel.querySelector('[data-quota-description]').textContent=level+' weekly quota alert';
 quotaPanel.hidden=false;
 const box=button.getBoundingClientRect(), size=quotaPanel.getBoundingClientRect();
 quotaPanel.style.left=Math.max(8,Math.min(box.left-8,innerWidth-size.width-8))+'px';
 quotaPanel.style.top=Math.max(8,Math.min(box.bottom+8,innerHeight-size.height-8))+'px';
 quotaClear.focus({preventScroll:true});
 updates.abandon();
});
document.addEventListener('pointerdown',event=>{
 if(quotaButton && !quotaPanel.contains(event.target) && !(event.target instanceof Element
     && event.target.closest('[data-quota-account]'))) closeQuota(false);
});
document.addEventListener('keydown',event=>{
 if(event.key==='Escape' && quotaButton){event.preventDefault();closeQuota(true);}
});
// The warning of the account leaves at the press. A failed clear brings it back.
quotaClear.addEventListener('click',async()=>{
 if(!quotaButton) return;
 const button=quotaButton, {quotaAccount,quotaLevel,quotaReset}=button.dataset;
 const cell=button.closest('td'), hadFocus=quotaPanel.contains(document.activeElement);
 const icons=[...view.querySelectorAll('[data-quota-account]')].filter(icon=>icon.dataset.quotaAccount===quotaAccount);
 quotaSaves.add(quotaAccount);showActionFailure(message);updates.abandon();
 closeQuota(false);
 for(const icon of icons) icon.hidden=true;
 if(hadFocus){cell.tabIndex=-1;cell.focus({preventScroll:true});}
 try{
  const response=await heldFetch.setting(location.pathname,{method:'POST',signal:pageRequestSignal(),
   headers:{'Content-Type':'application/x-www-form-urlencoded'},
   slot:'quota/'+quotaAccount,itemName:quotaAccount,buttonName:'Clear',
   body:new URLSearchParams({quota_account:quotaAccount,quota_level:quotaLevel,quota_reset:quotaReset})});
  await pageSaveReply(response);
  noteSaveSuccess('Accounts');
  for(const icon of icons) icon.remove();
  window.parent.postMessage('accounts-quota-cleared',location.origin);
 }catch(error){
  for(const icon of icons) icon.hidden=false;
  showSaveFailure(message,'Accounts',error);
 }finally{
  quotaSaves.delete(quotaAccount);updates.changed();
  if(!hold()) void updates.refresh(true);
 }
});
saveOutbox.resume();
showRefusedActions();
showWaitingActions();
renderMemberProfiles();
void readMoveReceipts();
for(const name of ['resize','scroll']) addEventListener(name,()=>closeQuota(false),{passive:true});
for(const name of ['resize','scroll']) addEventListener(name,positionMoveDialog,{passive:true});
})();"""
VERSION_PARTS = (POPUP, MOVE_DIALOG, MOVE_PROFILE_FIELDS, MOVE_PREVIEW, QUOTA_PANEL, STYLE, SCRIPT)
SCRIPT_VERSION = page_version.script_version(*VERSION_PARTS)


if __name__ == "__main__":
    status = main()
    # The child has closed its files, released its locks and reaped its children.
    # Only the two output streams need a flush.
    _ = cast(object, sys.stdout.flush())
    _ = cast(object, sys.stderr.flush())
    os._exit(status)
