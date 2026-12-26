"""Show every alert by section: its state, what starts it, its threshold, receiver, repeat, clear, program and switch."""
from __future__ import annotations

import enum
import html
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime

from scripts.alerts import active, registry, switch
from scripts.disks import disks_page
from scripts.lib import conf
from scripts.lib.user_zone import shown_time, user_zone, zone_label
from scripts.message.address import STAFF_PREFIX
from scripts.production import duty_alert, producer_map, staff
from scripts.review_links import change_page, console_theme, console_tune, latest_save, page_frame, page_version, setting_controls

PAGE_PATH = f"/{change_page.CONSOLE_FOLDER}/alerts.html"
# These alerts keep the on/off setting that nate set before the page: (file, key). Every other switch is in alerts.conf.
OWN_SETTINGS = {18: ("gate", "nightly_result_push")}
STAFF_ADDRESS = re.compile(re.escape(STAFF_PREFIX) + r"([\w-]+)")
DETAIL_CLASSES = {"What happened": ' class="happened"', "Notice": ' class="quote"'}


class State(enum.Enum):
    ACTIVE = "red"
    WORKING = "green"


LEGEND = ((State.ACTIVE, "Active"), (State.WORKING, "Working"))
# Heads in column order: the sort key name, the label, and whether the column sorts.
HEADS = (("dot", "", False), ("num", "#", True), ("name", "Alert", True), ("start", "Starts when", True),
         ("value", "Threshold", True), ("to", "Goes to", True), ("rep", "Repeats", True), ("clear", "Clears when", True),
         ("prog", "Program", True), ("on", "On", False))


@dataclass(frozen=True)
class Row:
    alert: registry.Alert
    state: State
    opened: active.ActiveAlert | None
    # The live config values, read once for each render.
    threshold: str
    repeats: str
    # The live switch: True on, False off, None when the alert has no switch or its setting cannot be read.
    on: bool | None


@dataclass(frozen=True)
class DutyReceiver:
    duty: staff.Duty
    recipient: duty_alert.Recipient
    name: str


@dataclass(frozen=True)
class DutyWithoutReceiver:
    duty: staff.Duty


@dataclass(frozen=True)
class ReceiverUnavailable:
    """The duty or its holder could not be read."""


def page_url() -> str:
    """Return the fixed page path for config/console.conf."""
    return PAGE_PATH


def state_of(alert: registry.Alert, found: dict[int, active.ActiveAlert]) -> State:
    return State.ACTIVE if alert.number in found else State.WORKING


def reading_order(text: str) -> str:
    """The key that puts shown text from A to Z: case does not count, and a number sorts by its value."""
    return re.sub(r"\d+", lambda number: number[0].zfill(20), text.casefold())


def shown_sections() -> list[tuple[str, list[registry.Alert]]]:
    """Each group title with its alerts, from A to Z: the one order of the index and the details."""
    return [(section.title, sorted(section.alerts, key=lambda alert: reading_order(alert.name)))
            for section in sorted(registry.SECTIONS, key=lambda section: reading_order(section.title))]


def worst(rows: list[Row]) -> State:
    return State.ACTIVE if any(row.state is State.ACTIVE for row in rows) else State.WORKING


def nav_alert(now: float | None = None) -> dict[str, str]:
    """Count active alerts in the registry for the navigation mark."""
    found = active.active(now)
    count = sum(alert.number in found for alert in registry.alerts())
    if count:
        return {"level": "urgent", "name": f"{count} alert{'' if count == 1 else 's'} active"}
    return {"level": "none", "name": ""}


def switchable(alert: registry.Alert) -> bool:
    return alert.switch is registry.Switch.ON


def own_settings() -> dict[int, bool | None]:
    """Each own on/off setting by alert number; None when it cannot be read."""
    states: dict[int, bool | None] = {}
    for number, (file, key) in OWN_SETTINGS.items():
        try:
            states[number] = conf.read(file).text(key) == "on"
        except (conf.Unusable, KeyError, ValueError):
            states[number] = None
    return states


def switch_state(alert: registry.Alert, off: frozenset[int] | None, own: dict[int, bool | None]) -> bool | None:
    if not switchable(alert):
        return None
    if alert.number in own:
        return own[alert.number]
    return None if off is None else alert.number not in off


def save_switch(number: str, value: str) -> console_tune.Saved | console_tune.Refused | console_tune.SaveFailed:
    """Save one row's switch through tune."""
    alert = next((alert for alert in registry.alerts() if str(alert.number) == number), None)
    if alert is None or not switchable(alert):
        return console_tune.Refused("This alert has no switch.")
    if value not in ("on", "off"):
        return console_tune.Refused("Use on or off.")
    words = f"{alert.name} alert {value} with the switch on the console Alerts page"
    why = f"The user switched the {alert.name} alert {value} on the console Alerts page."
    if alert.number in OWN_SETTINGS:
        file, key = OWN_SETTINGS[alert.number]
        return console_tune.publish_setting(file, key, value, why=why, user_words=words)
    off = switch.switched_off()
    if off is None:
        return console_tune.SaveFailed("The Alerts switch setting cannot be read.")
    return console_tune.publish_setting(switch.FILE, switch.KEY, switch.changed(off, alert.number, value == "on"),
                                        why=why, user_words=words)


def _receiver_duty(route: registry.DutyRoute | registry.CodeDuty, configs: registry.Configs) -> staff.Duty:
    if isinstance(route, registry.CodeDuty):
        return route.duty
    settings = configs.file(route.file)
    if settings is None:
        raise conf.Unusable(f"Could not read {route.file}.conf.")
    return duty_alert.parse(route.key, settings.text(route.key))


def move_receiver(number: str, expected_duty: str, recipient: str) -> staff.DutyMove:
    """Move one current duty of the alert through the staff authority."""
    alert = next((alert for alert in registry.alerts() if str(alert.number) == number), None)
    routes = ([part for part in alert.receivers if isinstance(part, (registry.DutyRoute, registry.CodeDuty))]
              if alert is not None else [])
    if not routes:
        raise staff.StaffRefused("This alert has no receiver duty.")
    configs = registry.Configs()
    duty = next((duty for route in routes if (duty := _receiver_duty(route, configs)) == expected_duty), None)
    if duty is None:
        raise staff.StaffRefused("The alert duty changed. Open the receiver control again.")
    return staff.move_duty(duty, recipient)


def _duty_producer(duty: staff.Duty, record: staff.StaffSnapshot) -> str:
    holder = staff.duty_holder(record, duty)
    if isinstance(holder, staff.NoDutyHolder):
        raise ValueError(f"No agent holds the duty {duty}.")
    mapped = producer_map.producer_for(holder.id, record)
    if not isinstance(mapped, producer_map.MappedProducer):
        raise ValueError(f"The producer of {holder.name} is unknown.")
    return record.page_name(mapped.producer.id)


def _receiver(
    number: int, part: registry.Receiver, configs: registry.Configs, record: staff.StaffSnapshot | ReceiverUnavailable,
) -> str | DutyReceiver | DutyWithoutReceiver | ReceiverUnavailable:
    if isinstance(part, str):
        return part
    if isinstance(record, ReceiverUnavailable):
        return record
    try:
        if isinstance(part, registry.DutyProducer):
            return _duty_producer(part.duty, record)
        duty = _receiver_duty(part, configs)
        try:
            recipient = duty_alert.recipient(duty, record)
        except duty_alert.FallbackUnavailable:
            return DutyWithoutReceiver(duty)
    except (KeyError, OSError, ValueError, staff.StaffRefused) as error:
        print(f"alerts receiver {number}: {error}", file=sys.stderr)
        return ReceiverUnavailable()
    return DutyReceiver(duty, recipient, record.page_name(recipient.staff_id))


def _receiver_html(
    number: int, receiver: str | DutyReceiver | DutyWithoutReceiver | ReceiverUnavailable,
) -> tuple[str, str]:
    """The name to sort by and the markup of one receiver."""
    if isinstance(receiver, str):
        return receiver, f"<span data-receiver-name>{html.escape(receiver)}</span>"
    if isinstance(receiver, ReceiverUnavailable):
        return "Receiver unavailable", '<span class="receiver-empty" data-receiver-name>Receiver unavailable</span>'
    missing = ""
    if isinstance(receiver, DutyWithoutReceiver):
        name = "No duty holder"
        current = holder = ""
        label_style = ' class="receiver-empty"'
    else:
        name = receiver.name
        current = html.escape(receiver.recipient.staff_id)
        label_style = ""
        holder = current if receiver.recipient.missing_duty is None else ""
        if not holder:
            missing = '<span class="receiver-empty" data-no-holder>No duty holder</span>'
    tip = f"{name} holds the duty {receiver.duty}" if holder else f"No agent holds the duty {receiver.duty}"
    notice = f'alert-receiver-failure-{number}-{receiver.duty}'
    button = (f'<button type="button" class="receiver-control" data-receiver="{number}" data-duty="{receiver.duty}"'
              f' data-holder="{holder}" data-current="{current}" data-receiver-tip="{html.escape(tip)}"'
              ' aria-haspopup="dialog" aria-expanded="false" aria-controls="alert-receiver-menu"'
              f' aria-describedby="alert-receiver-tip {notice}">'
              f'<span data-receiver-name{label_style}>{html.escape(name)}</span>{RECEIVER_CHEVRON}</button>')
    return name, button + missing + page_frame.action_failure(notice)


def _receivers_html(alert: registry.Alert, configs: registry.Configs,
                    record: staff.StaffSnapshot | ReceiverUnavailable) -> tuple[str, str]:
    """The sort text and the markup of the Goes to cell, with one line for each receiver."""
    names: list[str] = []
    lines: list[str] = []
    for part in alert.receivers:
        name, markup = _receiver_html(alert.number, _receiver(alert.number, part, configs, record))
        before = "" if isinstance(part, str) else html.escape(part.before)
        names.append(name)
        lines.append(f'<div class="receiver-line">{before}{markup}</div>')
    return " · ".join(names), "".join(lines)


def _receiver_menu(record: staff.StaffSnapshot | ReceiverUnavailable) -> str:
    if isinstance(record, ReceiverUnavailable):
        return ""
    candidates = [row for row in record.rows if staff.can_take_duty(row)]
    groups: list[str] = []
    for kind, title in (("showrunner", "Showrunners"), ("producer", "Producers"), ("unit", "Units")):
        members = sorted((row for row in candidates if row.kind == kind), key=lambda row: (row.name.casefold(), row.id))
        choices = "".join(
            f'<button type="button" class="receiver-option" data-recipient="{html.escape(row.id)}"'
            + f' title="{html.escape(record.qualified_name(row))}" aria-pressed="false">'
            + f'<span aria-hidden="true"></span>{html.escape(row.name)}</button>' for row in members)
        heading = f'<h3 id="receivers-{kind}">{title} <span data-receiver-count>{len(members)}</span></h3>'
        groups.append(f'<div class="receiver-group" role="group" aria-labelledby="receivers-{kind}">'
                      + f'{heading}<div class="receiver-options">{choices}</div></div>')
    return ('<div id="alert-receiver-tip" class="receiver-tip" role="tooltip" hidden></div>'
            '<div id="alert-receiver-menu" class="receiver-menu" role="dialog" aria-label="Change alert receiver" hidden>'
            '<input type="search" aria-label="Search agents" placeholder="Search agents" data-receiver-search>'
            f'<div class="receiver-groups">{"".join(groups)}</div>'
            '<p class="receiver-empty" data-receiver-empty hidden>No agents in this view.</p></div>')


def _since(moment: float) -> str:
    when = datetime.fromtimestamp(moment, user_zone())
    return f"{shown_time(when)} {zone_label(when)}"


def _shown_text(text: str, record: staff.StaffSnapshot | ReceiverUnavailable) -> str:
    """Show each staff address as the present name, and each time mark in the zone of the user."""
    def name(address: re.Match[str]) -> str:
        return staff.NAME_UNAVAILABLE if isinstance(record, ReceiverUnavailable) else record.page_name(address[1])

    text = STAFF_ADDRESS.sub(name, text)
    return active.TIME_MARK.sub(lambda mark: _since(float(mark[1])), text)


def detail(row: Row, record: staff.StaffSnapshot | ReceiverUnavailable) -> str:
    alert = row.alert
    found = row.opened
    if found is None:
        return ""
    items = (("What happened", found.happened), ("Since", _since(found.since)), ("Action", found.action),
             ("Notice", found.notice), ("Sent to", found.sent_to), ("Clears when", found.clears))
    cells: list[str] = []
    for name, value in items:
        text = html.escape(_shown_text(value, record) or "—")
        if name == "Action" and alert.number == registry.DISKS_REPORT_ALERT:
            try:
                url = disks_page.repair_url()
            except (OSError, ValueError) as error:
                print(f"alerts Disks link: {error}", file=sys.stderr)
            else:
                text = f'<a href="{html.escape(url)}" target="_top">{text}</a>'
        cells.append(f'<dt>{html.escape(name)}</dt><dd{DETAIL_CLASSES.get(name, "")}>{text}</dd>')
    return (f'<tr class="detail" data-detail="{alert.number}" hidden><td colspan="{len(HEADS)}">'
            f'<dl class="alert-detail">{"".join(cells)}</dl></td></tr>')


def _switch(row: Row) -> str:
    alert = row.alert
    if not switchable(alert):
        tip = f' title="{html.escape(alert.locked)}"' if alert.locked else ""
        return f"<span{tip}>{html.escape(alert.switch.value)}</span>"
    if row.on is None:
        return "—"
    return setting_controls.switch(f"{alert.name} on", on=row.on,
                                   binding=setting_controls.SwitchData(setting_controls.SwitchHook.ALERT, str(alert.number)))


def _value(row: Row) -> str:
    shown = html.escape(row.threshold)
    source = registry.parts_source(row.alert.threshold)
    return f'<span class="keyed" title="{html.escape(source, quote=True)}">{shown}</span>' if source else shown


def row_html(row: Row, configs: registry.Configs, record: staff.StaffSnapshot | ReceiverUnavailable) -> str:
    alert = row.alert
    opens = row.state is State.ACTIVE
    name = html.escape(alert.name)
    opener = ((f'<button type="button" class="opener" aria-expanded="false" data-open="{alert.number}">'
               f'{CHEVRON}{name}</button>') if opens else f'<span class="opener"><i class="pad"></i>{name}</span>')
    program = html.escape(alert.program).replace("/", "/<wbr>")
    starts = registry.row_text(alert.starts, configs)
    goes_to, receiver = _receivers_html(alert, configs, record)
    clears = registry.row_text(alert.clears, configs)
    sort = {"num": str(alert.number), "name": reading_order(alert.name), "start": starts,
            "value": row.threshold, "to": goes_to, "rep": row.repeats, "clear": clears, "prog": alert.program}
    keys = "".join(f' data-sort-{key}="{html.escape(value.casefold(), quote=True)}"' for key, value in sort.items())
    return ((f'<tr id="alert-{alert.number}" data-state="{row.state.value}"{keys}>'
            f'<td class="dotcell"><i class="dot {row.state.value}"></i></td><td class="num">{alert.number}</td>'
            f'<td class="name">{opener}</td><td>{html.escape(starts)}</td>'
            f'<td class="value">{_value(row)}</td><td>{receiver}</td>'
            f'<td>{html.escape(row.repeats)}</td><td>{html.escape(clears)}</td>'
             f'<td class="program">{program}</td><td class="toggle">{_switch(row)}</td></tr>') + detail(row, record))


def slug(title: str) -> str:
    return "alerts-" + re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")


def meta(rows: list[Row]) -> str:
    total = f"{len(rows)} alerts"
    count = sum(row.state is State.ACTIVE for row in rows)
    return f'{total} · <span class="{State.ACTIVE.value}">{count} active</span>' if count else total


def head() -> str:
    cols = "".join(f'<col class="c-{key}">' for key, _, _ in HEADS)
    cells = "".join(f'<th data-sort="{key}" aria-sort="none"><button type="button" class="sort">{label}{UPDOWN}</button></th>'
                    if sorts else f'<th>{label}</th>' for key, label, sorts in HEADS)
    return f'<colgroup>{cols}</colgroup><thead><tr>{cells}</tr></thead>'


def section_html(title: str, rows: list[Row], configs: registry.Configs,
                 record: staff.StaffSnapshot | ReceiverUnavailable) -> str:
    state = worst(rows)
    opened = " open" if state is State.ACTIVE else ""
    return (f'<details class="alerts-group" id="{slug(title)}" data-section{opened}>'
            f'<summary>{CHEVRON}<i class="dot {state.value}"></i><span class="title">{html.escape(title)}</span>'
            f'<span class="meta">{meta(rows)}</span></summary>'
            f'<div class="alerts-wrap"><table class="alerts">{head()}<tbody>'
            f'{"".join(row_html(row, configs, record) for row in rows)}</tbody>'
            f'</table></div></details>')


def content(now: float | None = None) -> str:
    found, configs, off, own = active.active(now), registry.Configs(), switch.switched_off(), own_settings()
    record: staff.StaffSnapshot | ReceiverUnavailable
    try:
        record = staff.snapshot()
    except (OSError, ValueError, staff.StaffRefused) as error:
        print(f"alerts staff: {error}", file=sys.stderr)
        record = ReceiverUnavailable()
    sections = [(title, [Row(alert, state_of(alert, found), found.get(alert.number),
                             registry.parts_text(alert.threshold, configs), registry.parts_text(alert.repeats, configs),
                             switch_state(alert, off, own))
                         for alert in alerts])
                for title, alerts in shown_sections()]
    every = [row for _, rows in sections for row in rows]
    roll = [f'<li><span class="overall"><i class="dot {worst(every).value}"></i>All alerts</span></li>']
    roll += [(f'<li><span class="line"><i class="dot {worst(rows).value}"></i>'
              f'<a class="sec" href="#{slug(title)}" data-section-link>{html.escape(title)}</a></span></li>')
             for title, rows in sections]
    chips = "".join((f'<button type="button" class="chip" aria-pressed="false" data-filter="{state.value}">'
                     f'<i class="dot {state.value}"></i>{word}</button>') for state, word in LEGEND)
    return ((f'<ul class="alerts-roll">{"".join(roll)}</ul>'
             f'<div class="alerts-bar"><div class="alerts-legend" role="group" aria-label="Filter">{chips}</div>'
             f'<button type="button" data-fold>{EXPAND_ALL}Expand all</button></div>')
            + "".join(section_html(title, rows, configs, record) for title, rows in sections)
            + '<p data-empty hidden>No alerts in this view.</p>' + _receiver_menu(record))


def render(now: float | None = None) -> bytes:
    started, read_at = time.perf_counter(), time.time()
    settings = conf.read("review_links")
    seconds = settings.number("page_refresh_seconds")
    request_timeout = settings.whole("page_request_timeout_seconds")
    body = (STYLE + page_frame.title("Alerts", "alerts", SCRIPT_VERSION)
            + page_frame.action_failure("alert-action-failure")
            + f'<div data-alerts data-refresh-seconds="{seconds}" data-request-timeout-seconds="{request_timeout}">'
            + content(now) + '</div><script>' + SCRIPT + '</script>')
    return page_frame.complete_detail(page_frame.rendered(change_page.document(body, "Alerts", wide=True), started, read_at))


def _icon(paths: str) -> str:
    return ('<svg aria-hidden="true" focusable="false" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
            f'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">{paths}</svg>')


# Lucide icons (ISC license).
CHEVRON = _icon('<path d="m9 18 6-6-6-6"/>').replace("<svg", '<svg class="chev"', 1)
RECEIVER_CHEVRON = _icon('<path d="m6 9 6 6 6-6"/>')
EXPAND_ALL = _icon('<path d="m7 15 5 5 5-5"/><path d="m7 9 5-5 5 5"/>')
COLLAPSE_ALL = _icon('<path d="m7 20 5-5 5 5"/><path d="m7 4 5 5 5-5"/>')
UPDOWN = _icon('<path d="m7 15 5 5 5-5"/><path d="m7 9 5-5 5 5"/>').replace("<svg", '<svg data-sort-icon="none"', 1)
ARROW_UP = _icon('<path d="m5 12 7-7 7 7"/><path d="M12 19V5"/>')
ARROW_DOWN = _icon('<path d="M12 5v14"/><path d="m19 12-7 7-7-7"/>')
OCTAGON = _icon(('<path d="M12 16h.01"/><path d="M12 8v4"/><path d="M15.312 2a2 2 0 0 1 1.414.586l4.688 4.688A2 2 0 0 1 22 '
                 '8.688v6.624a2 2 0 0 1-.586 1.414l-4.688 4.688a2 2 0 0 1-1.414.586H8.688a2 2 0 0 1-1.414-.586l-4.688-'
                 '4.688A2 2 0 0 1 2 15.312V8.688a2 2 0 0 1 .586-1.414l4.688-4.688A2 2 0 0 1 8.688 2z"/>'))

STYLE = '''<style>[hidden]{display:none!important}
main.page-wide{max-width:none}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;flex:none}
.dot.green{background:#4fb477}.dot.red{background:var(--error)}
.alerts-roll{list-style:none;margin:0 0 18px;padding:0;border:1px solid var(--line);background:var(--card);border-radius:8px;box-sizing:border-box;max-width:/* Page list width */}
.alerts-roll li{border-bottom:1px solid var(--line)}.alerts-roll li:last-child{border-bottom:0}
.alerts-roll .overall,.alerts-roll .line{display:flex;align-items:center;gap:10px;padding:8px 14px;font-size:13.5px}
.alerts-roll .overall{font-weight:600;font-size:14px}
.alerts-roll a.sec{color:var(--accent);text-decoration:none}.alerts-roll a.sec:hover{text-decoration:underline}
.alerts-bar{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;margin:0 0 14px}
.alerts-bar>button{background:transparent;border:1px solid var(--line);border-radius:6px;padding:5px 12px;font:inherit;
 font-size:13px;color:var(--ink);display:inline-flex;align-items:center;gap:6px;cursor:pointer;margin:0;min-height:0}
.alerts-bar svg{width:16px;height:16px;flex:none}
.alerts-legend{display:flex;gap:6px;flex-wrap:wrap}
.alerts-legend .chip{display:inline-flex;align-items:center;gap:7px;background:transparent;border:1px solid transparent;
 border-radius:14px;padding:3px 11px;font:inherit;font-size:13px;color:var(--ink-2);cursor:pointer;margin:0;min-height:0}
.alerts-legend .chip:hover{border-color:var(--line)}
.alerts-legend .chip[aria-pressed=true]{border-color:var(--accent);background:var(--filter-selected-bg);color:var(--filter-selected-ink)}
.alerts-legend.filtering .chip[aria-pressed=false]{opacity:.55}
.alerts-group{margin:0 0 10px}
.alerts-group summary{list-style:none;display:flex;align-items:center;gap:8px;min-height:0;padding:9px 12px;border:1px solid var(--line);
 border-radius:8px;background:var(--card);cursor:pointer}
.alerts-group summary::-webkit-details-marker{display:none}
.alerts-group[open] summary{border-radius:8px 8px 0 0;border-bottom:0}
.alerts-group summary .title{font-size:15px;font-weight:600;color:var(--ink)}
.alerts-group summary .meta{margin-left:auto;color:var(--ink-3);font-size:12.5px}
.alerts-group summary .meta .red{color:var(--error)}
svg.chev{width:16px;height:16px;color:var(--ink-3);flex:none}
.alerts-group[open] summary svg.chev{transform:rotate(90deg)}
.alerts-wrap{overflow-x:auto}
table.alerts{width:100%;min-width:980px;border-collapse:collapse;background:var(--card);border:1px solid var(--line);
 border-radius:0 0 8px 8px;font-size:13px;table-layout:fixed}
table.alerts th{text-align:left;font-weight:500;color:var(--ink-3);padding:8px 10px;border-bottom:1px solid var(--line)}
table.alerts td{padding:8px 10px;border-bottom:1px solid var(--line);color:var(--ink-2);vertical-align:middle;overflow-wrap:anywhere}
table.alerts tr:last-child td{border-bottom:0}
table.alerts th .sort{all:unset;cursor:pointer;display:inline}
table.alerts th .sort svg{width:13px;height:13px;vertical-align:-2px;margin-left:4px;color:var(--ink-3);opacity:.55}
table.alerts th[aria-sort=ascending],table.alerts th[aria-sort=descending]{color:var(--ink)}
table.alerts th[aria-sort=ascending] .sort svg,table.alerts th[aria-sort=descending] .sort svg{color:var(--ink);opacity:1}
table.alerts th .sort:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
table.alerts td.num{color:var(--ink-3);font-variant-numeric:tabular-nums}
table.alerts td.name{color:var(--ink);font-weight:500}
table.alerts td.dotcell{padding-right:0}table.alerts td.dotcell .dot{width:9px;height:9px;display:block}
table.alerts td.value .keyed{border-bottom:1px dotted var(--ink-3);color:var(--ink);cursor:help}
table.alerts td.program{font-family:ui-monospace,monospace;font-size:11.5px;overflow-wrap:normal}
table.alerts td.toggle{white-space:nowrap;overflow-wrap:normal}
td.name .opener{all:unset;display:inline-flex;align-items:center;gap:4px;cursor:default}
td.name button.opener{cursor:pointer}td.name button.opener:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
td.name .opener .pad{width:14px;flex:none}td.name .opener svg.chev{width:14px;height:14px}
td.name .opener[aria-expanded=true] svg.chev{transform:rotate(90deg)}
tr.detail td{background:var(--hover);padding:12px 16px 14px 86px}
dl.alert-detail{display:grid;grid-template-columns:150px 1fr;gap:6px 18px;margin:0;max-width:110ch;font-size:13px}
dl.alert-detail dt{color:var(--ink-3)}dl.alert-detail dd{margin:0;color:var(--ink)}
dl.alert-detail dd.happened,dl.alert-detail dd.quote{white-space:pre-line}
dl.alert-detail dd.quote{font-family:ui-monospace,monospace;font-size:12px;background:var(--card);border:1px solid var(--line);
 border-radius:6px;padding:6px 10px}
col.c-dot{width:3%}col.c-num{width:5%}col.c-name{width:11%}col.c-start{width:15%}col.c-value{width:11%}col.c-to{width:10%}
col.c-rep{width:9%}col.c-clear{width:11%}col.c-prog{width:18%}col.c-on{width:7%}
.receiver-control{display:inline-flex;align-items:center;gap:6px;max-width:100%;padding:4px 8px;margin:0;
 min-height:0;border:1px solid var(--line);border-radius:8px;background:transparent;color:var(--ink);font:inherit}
.receiver-control span{border-bottom:1px dotted var(--ink-3);text-align:start;min-width:0}
.receiver-control svg{width:13px;height:13px;flex:none;color:var(--ink-3)}
.receiver-control:hover,.receiver-control[aria-expanded=true]{background:var(--hover)}
.receiver-line+.receiver-line{margin-top:6px}
.receiver-empty{color:var(--ink-3)}
[data-no-holder]{display:inline-block;margin-inline-start:6px}
.receiver-control ~ .action-failure{margin:4px 0 0}
.receiver-menu{position:fixed;z-index:5;width:min(560px,calc(100vw - 16px));box-sizing:border-box;
 padding:10px;border:1px solid var(--line);border-radius:8px;background:var(--card);
 box-shadow:0 8px 24px #0005;overflow:auto;overscroll-behavior:contain}
.receiver-menu input{box-sizing:border-box;width:100%;padding:8px 10px;margin:0 0 12px;
 border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--ink);font:inherit;font-size:13px}
.receiver-menu input::placeholder{color:var(--ink-3)}
.receiver-menu input:focus-visible{outline:1px solid var(--accent);outline-offset:0}
.receiver-groups{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
.receiver-group h3{display:flex;flex-wrap:wrap;justify-content:space-between;gap:2px 6px;
 margin:0;padding:2px 8px 6px;font-size:13px;font-weight:600;color:var(--ink)}
.receiver-group h3 span{font-weight:400;color:var(--ink-3)}
.receiver-options{max-height:180px;overflow:auto;overscroll-behavior:contain}
.receiver-option{display:flex;align-items:center;gap:8px;width:100%;min-height:36px;margin:0;padding:6px 8px;
 border:0;border-radius:4px;background:transparent;color:var(--ink);font:inherit;font-size:14px;text-align:start;
 overflow-wrap:anywhere}
.receiver-option:is(:hover,:focus-visible,[aria-pressed=true]){background:var(--hover)}
.receiver-option[aria-pressed=true]:not(:focus-visible){outline:none}
.receiver-option span{width:13px;height:13px;box-sizing:border-box;flex:none;border:1px solid var(--ink-3);
 border-radius:50%;background:var(--hover)}
.receiver-option[aria-pressed=true] span{border-color:var(--accent);background:var(--accent);
 box-shadow:inset 0 0 0 2px var(--card)}
.receiver-tip{position:fixed;z-index:6;width:max-content;max-width:calc(100vw - 16px);box-sizing:border-box;
 pointer-events:none;padding:7px 11px;background:var(--receiver-tip-bg);color:var(--receiver-tip-ink);
 border-radius:6px;font-size:12px;font-weight:500;box-shadow:0 3px 12px #0002}
'''.replace("/* Page list width */", console_theme.PAGE_LIST_WIDTH) + console_theme.palette("--receiver-tip-bg:#192339;--receiver-tip-ink:#fff",
                            "--receiver-tip-bg:#e4eaf4;--receiver-tip-ink:#10151e",
                            "--receiver-tip-bg:#fff;--receiver-tip-ink:#000") + setting_controls.SWITCH_STYLE + '</style>'

SCRIPT = (page_frame.HELD_SEND_SCRIPT + page_frame.DETAIL_END_SCRIPT + page_frame.REFRESH_SCRIPT + page_frame.ACTION_STATUS_SCRIPT + page_frame.PAGE_SAVE_SCRIPT
          + latest_save.SCRIPT) + r'''(() => {
const ICONS=''' + "{none:" + repr(UPDOWN) + ",ascending:" + repr(ARROW_UP) + ",descending:" + repr(ARROW_DOWN) + "}" + r''';
const FOLD={expand:''' + repr(EXPAND_ALL + "Expand all") + ",collapse:" + repr(COLLAPSE_ALL + "Collapse all") + r'''};
let content=document.querySelector('[data-alerts]'),active=false,generation=0,saving=0;
let receiverButton=null,tipButton=null;
const receiverMenu=()=>content.querySelector('#alert-receiver-menu');
const receiverTip=()=>content.querySelector('#alert-receiver-tip');

function positionReceiver(){
 const button=receiverButton || tipButton;
 if(!button) return;
 const anchor=button.getBoundingClientRect(),gap=6,edge=8;
 const menu=receiverMenu(),tip=receiverTip();
 if(receiverButton){
  const below=innerHeight-anchor.bottom-gap-edge,above=anchor.top-gap-edge;
  menu.style.maxHeight='';
  const opensBelow=menu.offsetHeight<=below || below>=above;
  menu.style.maxHeight=Math.max(0,opensBelow ? below : above)+'px';
  menu.style.left=Math.max(edge,Math.min(anchor.left,innerWidth-menu.offsetWidth-edge))+'px';
  menu.style.top=(opensBelow ? anchor.bottom+gap : anchor.top-gap-menu.offsetHeight)+'px';
 }
 if(!tip.hidden){
  const left=anchor.left-tip.offsetWidth-12;
  tip.style.left=Math.max(edge,Math.min(left<edge ? anchor.left : left,innerWidth-tip.offsetWidth-edge))+'px';
  const top=left<edge || anchor.bottom+gap+tip.offsetHeight>innerHeight-edge
    ? anchor.top-gap-tip.offsetHeight : anchor.bottom+gap;
  tip.style.top=Math.max(edge,top)+'px';
 }
}
function showReceiverTip(button){
 const tip=receiverTip();
 tipButton=button;tip.textContent=button.dataset.receiverTip;tip.hidden=false;positionReceiver();
}
function hideReceiverTip(){
 tipButton=null;
 const tip=receiverTip();
 if(tip) tip.hidden=true;
}
function closeReceiver(restoreFocus=false){
 if(!receiverButton) return;
 const button=receiverButton;
 receiverButton=null;receiverMenu().hidden=true;hideReceiverTip();
 button.setAttribute('aria-expanded','false');
 if(restoreFocus) button.focus({preventScroll:true});
}
function filterReceivers(){
 const menu=receiverMenu(),query=menu.querySelector('[data-receiver-search]').value.trim().toLowerCase();
 let shown=0;
 for(const group of menu.querySelectorAll('.receiver-group')){
  let count=0;
  for(const choice of group.querySelectorAll('[data-recipient]')){
   choice.hidden=!choice.title.toLowerCase().includes(query);
   if(!choice.hidden) count++;
  }
  group.querySelector('[data-receiver-count]').textContent=count;
  group.querySelector('.receiver-options').scrollTop=0;shown+=count;
 }
 menu.querySelector('[data-receiver-empty]').hidden=shown>0;
 positionReceiver();
}
function toggleReceiver(button){
 const alreadyOpen=receiverButton===button;
 closeReceiver();
 if(alreadyOpen) return;
 pageRefresh.abandon();
 receiverButton=button;button.setAttribute('aria-expanded','true');
 const menu=receiverMenu(),search=menu.querySelector('[data-receiver-search]');
 search.value='';
 for(const choice of menu.querySelectorAll('[data-recipient]')){
  choice.setAttribute('aria-pressed',String(choice.dataset.recipient===button.dataset.current));
 }
 menu.hidden=false;filterReceivers();showReceiverTip(button);search.focus({preventScroll:true});
}
// The server sorts the Goes to column by the same text.
function sortReceivers(row){
 row.dataset.sortTo=[...row.querySelectorAll('[data-receiver-name]')].map(label=>label.textContent).join(' · ').toLowerCase();
}
function updateReceivers(duty,recipient,name){
 for(const button of content.querySelectorAll('[data-receiver]')){
  if(button.dataset.duty!==duty) continue;
  button.dataset.holder=recipient;
  button.dataset.current=recipient;
  button.dataset.receiverTip=name+' holds the duty '+duty;
  const label=button.querySelector('[data-receiver-name]');
  label.textContent=name;label.classList.remove('receiver-empty');
  button.parentElement.querySelector('[data-no-holder]')?.remove();
  sortReceivers(button.closest('tr'));
 }
 hideReceiverTip();apply();
}
// The control shows the choice at the press (pageLatestSave). A failed save shows the saved state again.
async function saveAlert(values,buttonName){
 saving++;generation++;active=false;pageRefresh.abandon();
 let saved=false;
 try{
  const response=await heldFetch.setting(location.pathname,{method:'POST',signal:pageRequestSignal(),
   slot:values.duty ? 'receiver/'+values.duty : 'alert/'+values.alert,replace:true,
   itemName:document.getElementById('alert-'+values.alert).querySelector('.name').textContent.trim(),
   buttonName,hasWords:false,
   body:new URLSearchParams(values)});
  const reply=await pageSaveReply(response);
  saved=true;noteSaveSuccess('Alerts');
  return reply;
 }finally{saving--;pageRefresh.changed();if(saved && !saving) void pageRefresh.refresh(true);}
}
// The receiver cells of a duty as they are now, to show again after a failed save.
function receiverCells(duty){
 const cells=[...content.querySelectorAll('[data-receiver]')].filter(button=>button.dataset.duty===duty).map(button=>{
  const label=button.querySelector('[data-receiver-name]'),row=button.closest('tr');
  const empty=button.parentElement.querySelector('[data-no-holder]');
  const {holder,current,receiverTip}=button.dataset,text=label.textContent,style=label.className;
  return ()=>{
   Object.assign(button.dataset,{holder,current,receiverTip});
   label.textContent=text;label.className=style;sortReceivers(row);
   if(empty && !empty.isConnected) button.after(empty);
  };
 });
 return ()=>{cells.forEach(restore=>restore());hideReceiverTip();apply();};
}
// What the user chose stays across each refresh: the filter, the sort, the open sections and the open rows.
let filter='',sort={key:'name',order:'ascending'},opened=null;const rows=new Set();
function sections(){return [...content.querySelectorAll('[data-section]')];}
function apply(){
 content.querySelectorAll('[data-filter]').forEach(chip=>chip.setAttribute('aria-pressed',String(chip.dataset.filter===filter)));
 content.querySelector('.alerts-legend').classList.toggle('filtering',!!filter);
 let shown=0;
 for(const section of sections()){
  const body=section.querySelector('tbody'),list=[...body.querySelectorAll('tr[data-state]')];
  const value=row=>row.dataset['sort'+sort.key[0].toUpperCase()+sort.key.slice(1)] || '';
  list.sort((a,b)=>{const x=value(a),y=value(b);
   const order=sort.key==='num' ? Number(x)-Number(y) : x<y ? -1 : Number(x>y);
   return sort.order==='ascending' ? order : -order;});
  let count=0;
  for(const row of list){
   const detail=body.querySelector(`[data-detail="${row.id.slice(6)}"]`);
   body.append(row);if(detail) body.append(detail);
   row.hidden=!!filter && row.dataset.state!==filter;
   const open=rows.has(row.id) && !row.hidden;
   row.querySelector('[data-open]')?.setAttribute('aria-expanded',String(open));
   if(detail) detail.hidden=!open;
   if(!row.hidden) count++;
  }
  section.hidden=count===0;shown+=count;
  section.querySelectorAll('th[data-sort]').forEach(head=>{
   const state=head.dataset.sort===sort.key ? sort.order : 'none';
   head.setAttribute('aria-sort',state);
   const icon=head.querySelector('svg');if(icon && icon.dataset.sortIcon!==state){
    icon.outerHTML=ICONS[state].replace('<svg','<svg data-sort-icon="'+state+'"');}
  });
  if(opened) section.open=filter ? true : opened.has(section.id);
 }
 content.querySelector('[data-empty]').hidden=shown>0;
 const all=sections().every(section=>section.hidden || section.open),fold=content.querySelector('[data-fold]');
 fold.dataset.fold=all ? 'collapse' : 'expand';fold.innerHTML=FOLD[fold.dataset.fold];
}
function remember(){if(!filter) opened=new Set(sections().filter(section=>section.open).map(section=>section.id));}
function bind(){
 content.querySelectorAll('[data-filter]').forEach(chip=>chip.addEventListener('click',()=>{
  if(!opened) remember();
  filter=filter===chip.dataset.filter ? '' : chip.dataset.filter;apply();}));
 content.querySelector('[data-fold]').addEventListener('click',event=>{
  const open=event.currentTarget.dataset.fold==='expand';
  opened=new Set(open ? sections().map(section=>section.id) : []);
  if(!open) filter='';apply();});
 sections().forEach(section=>section.querySelector('summary').addEventListener('click',()=>setTimeout(()=>{
  if(!filter){remember();apply();}},0)));
 content.querySelectorAll('th[data-sort] .sort').forEach(button=>button.addEventListener('click',()=>{
  const key=button.closest('th').dataset.sort;
  sort=sort.key===key ? {key,order:sort.order==='ascending' ? 'descending' : 'ascending'} : {key,order:'ascending'};
  apply();}));
 content.querySelectorAll('[data-open]').forEach(button=>button.addEventListener('click',()=>{
  const id='alert-'+button.dataset.open;if(rows.has(id)) rows.delete(id); else rows.add(id);apply();}));
 content.querySelectorAll('[data-section-link]').forEach(link=>link.addEventListener('click',event=>{
  event.preventDefault();const section=document.getElementById(link.getAttribute('href').slice(1));
  if(!section) return;if(!opened) remember();opened.add(section.id);section.open=true;apply();
  scrollTo({top:section.getBoundingClientRect().top+scrollY-12,behavior:'instant'});}));
 const status=document.getElementById('alert-action-failure');
 content.querySelectorAll('[data-alert-switch]').forEach(button=>{
  const turn=pageLatestSave({
   saved:button.getAttribute('aria-checked')==='true',
   show:on=>button.setAttribute('aria-checked',String(on)),
   send:async on=>{
    const result=await saveAlert({alert:button.dataset.alertSwitch,switch:on ? 'on' : 'off'},button.getAttribute('aria-label'));
    return result.replaced ? result : on;
   },
   failed:failure=>showSaveFailure(status,'Alerts',failure),
  });
  button.addEventListener('click',()=>{
   showActionFailure(status);
   turn(button.getAttribute('aria-checked')!=='true');
  });
 });
 const receivers=new Map();
 content.querySelectorAll('[data-receiver]').forEach(button=>{
  const reveal=()=>{if(!receiverButton) showReceiverTip(button);};
  const dismiss=()=>{if(!receiverButton && tipButton===button) hideReceiverTip();};
  button.addEventListener('pointerenter',reveal);
  button.addEventListener('focus',reveal);
  button.addEventListener('pointerleave',dismiss);
  button.addEventListener('blur',dismiss);
  button.addEventListener('click',()=>toggleReceiver(button));
 });
 const menu=receiverMenu();
 if(!menu) return;
 menu.querySelector('[data-receiver-search]').addEventListener('input',filterReceivers);
 menu.addEventListener('click',event=>{
  const choice=event.target.closest('[data-recipient]');
  if(!choice || !receiverButton) return;
  const {receiver:alert,duty,holder}=receiverButton.dataset;
  const recipient=choice.dataset.recipient;
  closeReceiver(true);
  if(recipient===holder) return;
  const failure=document.getElementById('alert-receiver-failure-'+alert+'-'+duty);
  if(!receivers.has(duty)){
   const entry={failure};
   entry.choose=pageLatestSave({
    saved:receiverCells(duty),
    // A function is the saved state from before the first save; an object is a receiver.
    show:value=>typeof value==='function' ? value() : updateReceivers(duty,value.recipient,value.name),
    send:async value=>{
     const result=await saveAlert({alert:value.alert,duty,recipient:value.recipient},value.name);
     return result.replaced ? result : {recipient:value.recipient,name:result.receiver ?? value.name};
    },
    failed:error=>showSaveFailure(entry.failure,'Alerts',error),
   });
   receivers.set(duty,entry);
  }
  const entry=receivers.get(duty);
  entry.failure=failure;
  showActionFailure(failure);
  entry.choose({alert,recipient,name:choice.textContent.trim()});
 });
}
async function refresh(supersede=false,current=()=>true,pauseForTyping=()=>{}){
 if(active && !supersede) return;
 const request=++generation;active=true;
 try{
  const response=await fetch(location.pathname,{cache:'no-store'});
  if(!response.ok) throw new Error('HTTP '+response.status);
  const markup=await readCompleteDetail(response,'The page has no alert list.');
  const pause=pauseForTyping();if(pause) await pause;
  if(!current()) return;
  const page=new DOMParser().parseFromString(markup,'text/html');
  const fresh=page.querySelector('[data-alerts]');
  if(request!==generation || !current()) return;
  const newer=reloadForNewScript(page,()=>saving>0 || Boolean(receiverButton));
  if(newer || saving || receiverButton) return newer;
  if(!fresh) throw new Error('The page has no alert list.');
  if(!opened) remember();
  const top=scrollY,focus=document.activeElement;
  const place=focus?.dataset.open || focus?.dataset.filter || focus?.dataset.receiver || focus?.closest?.('th')?.dataset.sort || '';
  const duty=focus?.dataset.duty;
  hideReceiverTip();
  for(const notice of content.querySelectorAll('.action-failure:not([hidden])')){
   fresh.querySelector('#'+notice.id)?.replaceWith(notice);
  }
  content.replaceWith(fresh);content=fresh;bind();apply();
  if(place) content.querySelector(duty ? `[data-receiver="${place}"][data-duty="${duty}"]` :
   `[data-open="${place}"],[data-filter="${place}"],th[data-sort="${place}"] .sort`)?.focus({preventScroll:true});
  scrollTo({top,behavior:'instant'});return pageRefreshFacts(page);
 }finally{if(request===generation) active=false;}
}
bind();apply();
const pageRefresh=createPageRefresh(refresh,()=>content.dataset.refreshSeconds);
document.addEventListener('pointerdown',event=>{
 if(receiverButton && !receiverButton.contains(event.target) && !receiverMenu().contains(event.target)) closeReceiver();
});
document.addEventListener('focusin',event=>{
 if(receiverButton && !receiverButton.contains(event.target) && !receiverMenu().contains(event.target)) closeReceiver();
});
document.addEventListener('keydown',event=>{
 if(event.key==='Escape' && receiverButton){event.preventDefault();closeReceiver(true);}
});
addEventListener('resize',positionReceiver);
document.addEventListener('scroll',positionReceiver,true);
})();'''
VERSION_PARTS = (change_page.DOCUMENT_ASSETS, STYLE, SCRIPT)
SCRIPT_VERSION = page_version.script_version(*VERSION_PARTS)
