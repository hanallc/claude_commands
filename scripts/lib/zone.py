#!/usr/bin/env python3
"""Show or change the zone every time shown to the user is written in: the /zone command.

  zone.py                   the zone, its label and offset, and the time now; sends a queued Mac change
  zone.py set NAME          change it. NAME is an IANA zone (America/Curacao), the city of one
                            (Curacao, "New York"), or a label (AST) that only one zone uses
  zone.py drain [--pulled PATH]  send a change queued while the Mac was offline

`set` writes config/user_zone.conf live at once on natedev and on the Mac, as /tune does, and
tells every session on both machines with broadcast.py --all. The commit on main, the push and
the Mac pull follow through live_settings; none of them comes before the write. It runs on
natedev, whose ~/.claude main the Mac pulls from. When the Mac cannot be reached, its sessions'
message waits in the queue (<state>/zone/mac.json); a bare `zone.py` and each promotion's Mac
pull (merge_checkpoint.promote) send it. A name that is not a zone, or that names more than one,
is refused with exit 2 and the zones it could mean.

ZONE_SSH, ZONE_BROADCAST and ZONE_STATE replace ssh, broadcast.py and the state folder in tests.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import os
import platform
import re
import shlex
import subprocess
import sys
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from zoneinfo import ZoneInfo, available_timezones

from scripts.lib import conf as config, live_settings, mac_wake, main_publish, user_zone  # noqa: E402
from scripts.lib.main_publish import Refusal as Refusal
from scripts.lib.main_publish import checkout_of, first_line as _first_line, queue, read_queue
from scripts.lib.waiting_rows import locked_journal

MAC = "mac"
SENDER = "zone"
SUBJECT = "zone("
STEM = "user_zone"
KEY = "zone"
SHOWN_CANDIDATES = 3


def _words(text: str) -> list[str]:
    """`text` as case-folded words with no accents: "Curaçao", "curacao" and "CURACAO" match."""
    plain = "".join(char for char in unicodedata.normalize("NFKD", text) if not unicodedata.combining(char))
    return re.sub(r"[_\-\s]+", " ", plain).casefold().split()


def _offset(moment: datetime) -> str:
    """The moment's UTC offset as UTC-04:00."""
    text = moment.strftime("%z")
    return f"UTC{text[:3]}:{text[3:]}"


def _candidates(zones: list[str], now: datetime) -> str:
    """Up to SHOWN_CANDIDATES examples per UTC offset, so a reader sees which places differ."""
    groups: dict[str, list[str]] = {}
    for zone in zones:
        groups.setdefault(_offset(now.astimezone(ZoneInfo(zone))), []).append(zone)
    return "; ".join(f"{len(names)} at {offset} (such as {', '.join(names[:SHOWN_CANDIDATES])})"
                     for offset, names in sorted(groups.items()))


def resolve(name: str, now: datetime | None = None) -> str:
    """The one IANA zone `name` means. Raises Refusal when no zone or more than one matches."""
    wanted = name.strip()
    zones = available_timezones()
    exact = sorted(zone for zone in zones if zone.casefold() == wanted.casefold())
    if exact:
        return exact[0]
    at = now or datetime.now(timezone.utc)
    regional = sorted(zone for zone in zones if "/" in zone and not zone.startswith("Etc/"))
    by_city = [zone for zone in regional if _words(zone.rsplit("/", 1)[1]) == _words(wanted)]
    if len(by_city) == 1:
        return by_city[0]
    if by_city:
        raise Refusal(f"{wanted!r} is the city of {len(by_city)} zones: {_candidates(by_city, at)}; "
                      + "give the IANA zone")
    label = wanted.upper()
    by_label = [zone for zone in regional
                if any((moment.astimezone(ZoneInfo(zone)).tzname() or "") == label
                       for moment in (at, at + timedelta(days=182)))]
    if len(by_label) == 1:
        return by_label[0]
    if by_label:
        raise Refusal(f"{wanted!r} is the label of {len(by_label)} zones: {_candidates(by_label, at)}; "
                      + "name the place or the IANA zone")
    raise Refusal(f"no zone is named {wanted!r}; give the IANA zone of the place, such as America/Los_Angeles")


def describe(zone: str) -> str:
    """America/Curacao (AST, UTC-04:00); now 18:40 AST."""
    now = datetime.now(ZoneInfo(zone))
    label = now.tzname() or zone
    return f"{zone} ({label}, {_offset(now)}); now {now:%H:%M} {label}"


def stored(conf: Path) -> str:
    """Read the file's zone or recover a committed zone."""
    return user_zone.configured_zone_name(conf)


def _ssh(remote: str) -> subprocess.CompletedProcess[str] | str:
    return main_publish.ssh(remote, ssh_program=os.environ.get("ZONE_SSH") or "ssh", host=MAC)


def pull_mac(checkout: Path) -> main_publish.MacPulled | main_publish.MacPullFailed:
    return main_publish.pull_mac(checkout, ssh_program=os.environ.get("ZONE_SSH") or "ssh")


def _counted(output: str) -> tuple[bool, str]:
    """Count deliveries and name the missed recipients."""
    sent = 0
    missed: list[str] = []
    for line in output.splitlines():
        if "NOT sent" in line or re.search(r" - skipped(?=: |$)", line):
            missed.append(line)
        elif re.search(r" - sent\b", line):
            sent += 1
    return not missed, f"{sent} sent" + "".join(f"\n  {line}" for line in missed)


def broadcast(text: str, *, here: bool) -> tuple[bool, str]:
    """Send `text` to every session, on this machine only when `here`."""
    program = os.environ.get("ZONE_BROADCAST") or str(Path(__file__).resolve().parents[1] / "production/broadcast.py")
    done = subprocess.run([sys.executable, program, *(["--here"] if here else []), "--from", SENDER, "--all", text],
                          capture_output=True, text=True, check=False)
    delivered, summary = _counted(done.stdout)
    if done.returncode and delivered:
        return False, f"{summary}; broadcast.py: {_first_line(done)}"
    return delivered, summary


def broadcast_on_mac(text: str) -> tuple[bool, str]:
    from scripts.mac_test import mac_transport

    work = ('"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/production/broadcast.py" --here '
            + f"--from {SENDER} --all {shlex.quote(text)}")
    done = mac_transport.run_mac_command((), work, lambda argv: _ssh(argv[-1]))
    if isinstance(done, str):
        return False, f"not sent: {done}"
    delivered, summary = _counted(done.stdout)
    if delivered and (not isinstance(done, mac_transport.MacCommandExited) or done.status):
        return False, f"{summary}; broadcast.py: {mac_transport.failure_line(done)}"
    return delivered, summary


def notice(zone: str, before: str) -> str:
    now = datetime.now(ZoneInfo(zone))
    label = now.tzname() or zone
    return (f"The user's time zone is now {zone} ({label}, {_offset(now)}) as of {now:%H:%M} {label}; it was {before}. "
            + "config/user_zone.conf says so on both machines. Write every time you give the user "
            + f"in {label}, with its label. Write no present time. Write only future times, such as an ETA. "
            + "The tools add the present time. "
            + "Scripts that read user_zone.py change by themselves. Change any note of yours that names the old zone.")


def drain(checkout: Path | None, *, pulled: PurePosixPath | None) -> list[str]:
    """Pull each pending checkout, then send its queued zone notice."""
    change = read_queue()
    if isinstance(change, main_publish.NoPendingMacPull):
        return []
    ssh_program = os.environ.get("ZONE_SSH") or "ssh"
    messages: list[str] = []
    for pull in sorted(change.pulls, key=lambda item: isinstance(item, main_publish.MacCheckoutPull)):
        if isinstance(pull, main_publish.MacPullAwaitingPublication):
            messages.append(f"mac {pull.mac}: rerun production promotion to record the published commit")
            continue
        if isinstance(pull, main_publish.ProductionMacPull):
            outcome = main_publish.run_mac_pull(main_publish.production_pull_command(pull), ssh_program=ssh_program)
        elif pull.mac == pulled:
            main_publish.clear_mac_pull(pull)
            continue
        else:
            source = pull.source if isinstance(pull.source, Path) else checkout
            if source is None:
                messages.append(f"mac: the {change.label} change waits since {change.since}; run /zone on natedev")
                continue
            outcome = main_publish.pull_mac(source, mac=pull.mac, ssh_program=ssh_program)
        if isinstance(outcome, main_publish.MacPullFailed):
            messages.append(f"mac: the {change.label} change still waits since {change.since}: {outcome.reason}")
            continue
        main_publish.clear_mac_pull(pull)
    if messages:
        return messages
    delivered, summary = broadcast_on_mac(change.text) if change.text else (True, "no message")
    if not delivered:
        return [f"mac: pulled the {change.label} change; its message still waits: {summary}"]
    main_publish.clear_zone_notice(change)
    return [f"mac: took the {change.label} change queued at {change.since}; message {summary}"]


@dataclass(frozen=True)
class ZoneChange:
    """The active zone, the zone it replaced, and the notice result."""

    current: str
    previous: str
    delivered: bool | None


class ZoneChanged(Refusal):
    """Another change replaced the zone before Undo."""


type DeferDelivery = Callable[[Callable[[], bool]], None]


def change_zone(name: str, *, report: Callable[[str], None], expected: str = "",
                defer: DeferDelivery | None = None) -> ZoneChange:
    """Save the zone locally. Deliver the change now or let the caller schedule delivery."""
    if platform.system() == "Darwin":
        raise Refusal("run /zone on natedev: the Mac pulls ~/.claude main from there")
    zone = resolve(name)
    checkout = checkout_of(config.path(STEM))
    report(f"zone: {describe(zone)}")
    label = datetime.now(ZoneInfo(zone)).tzname() or zone
    message = f"{SUBJECT}{zone}): set with /zone ({label})"
    def undo_message(current: str) -> str:
        if current != expected:
            raise ZoneChanged("The time zone changed again. Select a city to change it.")
        return message

    saved = live_settings.stage_save(live_settings.WaitingChange(STEM, KEY, zone, message),
                                     describe=undo_message if expected else None)
    before = saved.replaced_value if isinstance(saved, live_settings.StagedSave) else zone
    if isinstance(saved, live_settings.UnchangedSave):
        report("was: the same; nothing to change")
    else:
        report(f"was: {before}")
        report(f"live now: {KEY}={zone}")

    def current() -> bool:
        if defer is None or isinstance(saved, live_settings.UnchangedSave):
            return True
        with locked_journal(live_settings.journal_path()) as pending:
            return pending.order(STEM, KEY) == saved.order

    def deliver() -> bool:
        delivered = True
        if isinstance(saved, live_settings.StagedSave):
            if not current():
                report(f"zone: a newer save replaced {zone} before delivery")
                return True
            mac = live_settings.write_mac(STEM, KEY, zone, order=saved.order)
            report(mac)
            if not isinstance(mac, live_settings.MacWriteSuperseded) and current():
                text = notice(zone, before)
                if mac.startswith("mac: live now"):
                    delivered, summary = broadcast(text, here=False)
                else:
                    since = datetime.now(ZoneInfo(zone)).strftime("%Y-%m-%d %H:%M %Z")
                    queue(main_publish.PendingMacPull(label=zone, text=text, since=since, reason=mac))
                    _ = mac_wake.start()
                    delivered, summary = broadcast(text, here=True)
                report(f"broadcast: {summary}")
            report("main: waiting; the next merge or the notes timer adds this row")
        for line in drain(checkout, pulled=None):
            report(line)
        return delivered

    if defer is None:
        return ZoneChange(zone, before, deliver())
    defer(deliver)
    return ZoneChange(zone, before, True if isinstance(saved, live_settings.UnchangedSave) else None)


def set_zone(name: str) -> int:
    """Save the zone and return the CLI status."""
    return 0 if change_zone(name, report=print).delivered else 1


def show() -> int:
    print(f"zone: {describe(user_zone.user_zone_name())}")
    checkout = None if platform.system() == "Darwin" else checkout_of(config.path(STEM))
    for line in drain(checkout, pulled=None):
        print(line)
    return 0


def main(arguments: list[str]) -> int:
    try:
        match arguments:
            case []:
                return show()
            case ["set", name]:
                return set_zone(name)
            case ["drain"] | ["drain", "--pulled", _]:
                checkout = None if platform.system() == "Darwin" else checkout_of(config.path(STEM))
                pulled = PurePosixPath(arguments[2]) if len(arguments) == 3 else None
                for line in drain(checkout, pulled=pulled):
                    print(line)
                return 0
            case _:
                print("usage: zone.py [set NAME | drain [--pulled PATH]]", file=sys.stderr)
                return 2
    except (Refusal, ValueError) as error:
        print(f"zone: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
