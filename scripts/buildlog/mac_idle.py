"""Save the Mac idle reading, report its outage and repair known waits.

The machine watch reads the saved reading and sends the phone push.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections.abc import Iterable, Mapping
import hashlib
import json
import math
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

from scripts.alerts import switch
from scripts.buildlog import store
from scripts.lib.display_text import display_field
from scripts.production import hold_words

SCRIPTS = Path(__file__).resolve().parents[1]

if TYPE_CHECKING:
    from scripts.build_queue import admission_records
    from scripts.direct import step_record
    from scripts.mac_test import mac_test
    from scripts.buildlog import mac_idle_alert
    from zoneinfo import ZoneInfo
    from scripts.message.unit_labels import UnitLabels
else:
    from scripts.direct import step_record
    from scripts.buildlog import mac_idle_alert


@dataclass(frozen=True)
class MacIdlePaths:
    state: Path
    mac_state: Path
    admission: Path
    proc: Path = Path("/proc")


def watch_paths() -> MacIdlePaths:
    return MacIdlePaths(
        mac_idle_alert.state_dir(),
        Path(os.environ.get("MAC_TEST_STATE_DIR", "~/.local/state/mac-test")).expanduser(),
        store.root() / "admission",
        proc=Path(os.environ.get("VERIFY_PROC_ROOT", "/proc")),
    )


@dataclass(frozen=True)
class LiveProcess:
    pid: int
    parent: int
    start: str
    argv: tuple[str, ...]
    environment: dict[str, str]
    cwd: str


@dataclass(frozen=True)
class VerifyCall:
    call_id: str
    pid: int
    start: str
    repo: str
    package: str
    local_reason: str = ""
    kind: str = "test"
    wait_state: step_record.StepState = step_record.StepState.WAITING_MAC
    updated: str = ""


def read_record(path: Path) -> dict[str, object]:
    try:
        value = cast(object, json.loads(path.read_text()))
        return cast(dict[str, object], value) if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def write_record(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    _ = temporary.write_text(json.dumps(value) + "\n")
    os.replace(temporary, path)


def call_path(paths: MacIdlePaths, call_id: str) -> Path:
    return paths.state / "calls" / (hashlib.sha256(call_id.encode()).hexdigest() + ".json")


def read_process(entry: Path) -> LiveProcess:
    fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
    if fields[0] == "Z":
        raise ValueError("process has ended")
    argv = tuple(part.decode(errors="replace") for part in (entry / "cmdline").read_bytes().split(b"\0") if part)
    environment = dict(part.decode(errors="replace").split("=", 1)
                       for part in (entry / "environ").read_bytes().split(b"\0") if b"=" in part)
    return LiveProcess(int(entry.name), int(fields[1]), fields[19], argv, environment, str((entry / "cwd").readlink()))


def processes(proc: Path) -> dict[int, LiveProcess]:
    found: dict[int, LiveProcess] = {}
    for entry in proc.iterdir():
        if entry.name.isdecimal():
            try:
                process = read_process(entry)
                found[process.pid] = process
            except (OSError, ValueError, IndexError):
                continue
    return found


def belongs_to(process: LiveProcess, call: VerifyCall, live: dict[int, LiveProcess]) -> bool:
    seen: set[int] = set()
    while process.pid not in seen:
        if process.pid == call.pid:
            return process.start == call.start
        seen.add(process.pid)
        if process.parent not in live:
            return False
        process = live[process.parent]
    return False


@dataclass(frozen=True)
class AdmissionWaiters:
    waiters: list[admission_records.Waiter]


@dataclass(frozen=True)
class AdmissionQueryFailed:
    reason: str


def admission_waiters() -> AdmissionWaiters | AdmissionQueryFailed:
    from scripts.build_queue import admission_client, admission_protocol

    try:
        return AdmissionWaiters([row for _, row in admission_client.view().ordered])
    except admission_protocol.AdmissionUnavailable as error:
        return AdmissionQueryFailed(str(error))


def _waiting_evidence(call: VerifyCall, live: dict[int, LiveProcess],
                      waiters: list[admission_records.Waiter]) -> str:
    children = {pid: child for pid, child in live.items() if belongs_to(child, call, live)}
    for row in waiters:
        pid = row["pid"]
        if pid in children and children[pid].start == row["start_time"]:
            return "memory"
    for child in children.values():
        if (child.environment.get("BUILDLOG_CALL_ID") == call.call_id
                and "wait-local" in child.argv and any(Path(word).name == "build_targets.py" for word in child.argv)):
            return "build_hold"
        # verify.sh runs one check, then sleeps with BUILDLOG_ROUTING_WAIT until a watched path changes.
        if (child.environment.get("BUILDLOG_ROUTING_WAIT") == call.call_id
                or (call.call_id in child.argv and any(Path(word).name == "local_release_wait.py" for word in child.argv))):
            return "routing"
    return call.wait_state.value


def waiting_calls(paths: MacIdlePaths, live: dict[int, LiveProcess]) -> tuple[VerifyCall, ...]:
    calls: list[VerifyCall] = []
    old_diagnostics = read_record(paths.state / "step_diagnostics.json")
    diagnostics: dict[str, str] = {}
    for path in sorted(step_record.record_directory().glob("*.json")):
        record = step_record.read(path.stem)
        if isinstance(record, (step_record.StaleRecord, step_record.UnreadableRecord)):
            diagnostic = (f"ignored stale step record {record.call_id}" if isinstance(record, step_record.StaleRecord)
                          else f"ignored unreadable step record {record.call_id}: {record.reason}")
            diagnostics[path.name] = diagnostic
            if old_diagnostics.get(path.name) != diagnostic:
                print(f"Mac idle watch: {diagnostic}", file=sys.stderr)
            continue
        if not isinstance(record, step_record.StepRecord):
            continue
        disk_excluded = (isinstance(record.runs_on, step_record.AnyTarget) and bool(record.mac_disk_exclusions)) or (
            isinstance(record.runs_on, step_record.NatedevOnly) and record.runs_on.reason == "disk")
        if disk_excluded:
            if record.state not in (step_record.StepState.WAITING_HOLD, step_record.StepState.WAITING_MAC,
                                    step_record.StepState.ON_NATEDEV):
                continue
        elif (not step_record.mac_eligible(record)
              or record.state not in (step_record.StepState.WAITING_HOLD, step_record.StepState.WAITING_MAC)):
            continue
        process = live.get(record.pid)
        if process is None:
            try:
                process = read_process(paths.proc / str(record.pid))
            except (OSError, ValueError, IndexError):
                continue
            live[record.pid] = process
        if process.start != record.proc_start:
            continue
        calls.append(VerifyCall(record.call_id, record.pid, record.proc_start, str(record.repo),
                                step_record.package_name(record.package), "disk" if disk_excluded else "",
                                record.kind, record.state, record.updated))
    if diagnostics != old_diagnostics:
        write_record(paths.state / "step_diagnostics.json", diagnostics)
    return tuple(calls)


@dataclass(frozen=True)
class OutageMessage:
    since: int
    now: float
    key: str


def outage_key(saved: mac_idle_alert.SavedAlert) -> str:
    return f"mac-idle-showrunner-{int(saved['since'])}-{int(saved['changed'])}"


class RepairMessage:
    """A per-call repair notice rather than an outage notification."""


REPAIR_MESSAGE = RepairMessage()


def outage_repeat_minutes(since: float, now: float, settings: mac_idle_alert.MacIdleConfig) -> float:
    """Keep a retry inside the sender's window even after a long watch interruption."""
    return max(settings.repeat_minutes, (now - since + settings.alert_seconds) / 60)


def notify_build_queue(text: str, *, identity: OutageMessage | RepairMessage = REPAIR_MESSAGE) -> bool:
    from scripts.lib.process_failure import failure_detail
    from scripts.message import send_budget, session_send
    from scripts.notify import push_texts
    from scripts.production import duty_alert, staff

    try:
        duty = staff.Duty.BUILD_QUEUE_ALERTS
        recipient = duty_alert.recipient(duty)
        options: tuple[str, ...] = ()
        if isinstance(identity, OutageMessage):
            window = outage_repeat_minutes(identity.since, identity.now, mac_idle_alert.read_idle_config())
            options = ("--key", identity.key, "--repeat-minutes", str(window), "--recipient-key", f"duty:{duty}")
        command = session_send.send_argv("--to", recipient.address, "--from", "Mac idle watch",
                                         "--text", recipient.message(text), *options, urgent=False)
        sent = subprocess.run(command, capture_output=True, text=True, timeout=send_budget.seconds(), check=False)
        if sent.returncode != push_texts.SEND_RETRY_EXIT and sent.returncode in (0, 1):
            return True
        reason = failure_detail(sent)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        reason = str(error)
    print(f"Mac idle watch: build queue message failed: {display_field(reason)}", file=sys.stderr)
    return False


# The Mac idle row on the Alerts page (scripts/alerts/registry.py).
MAC_IDLE_ALERT = 3


def notify_repair(call: VerifyCall, cause: str) -> bool:
    """Report a repair for one waiting call. A switched-off alert counts as sent."""
    return not switch.allowed(MAC_IDLE_ALERT) or notify_build_queue(repair_message(call, cause))


def repair_message(call: VerifyCall, cause: str) -> str:
    return (f"Mac idle watch: {cause}\nRepo {call.repo}; call {call.call_id}; "
            + f"verify.sh {call.kind} {call.package}, pid {call.pid}. The Mac has no claim for at least "
            + f"{mac_idle_alert.read_idle_config().alert_seconds:g} seconds. "
            + "The call is still waiting on natedev. Check its wait and Mac result.")


@dataclass(frozen=True)
class LocalWorkOnMac:
    """A queue step or other local work runs on the Mac."""


@dataclass(frozen=True)
class GitHubJobOnMac:
    """Only a GitHub job works on the Mac, so an idle outage of the queue continues."""


@dataclass(frozen=True)
class FreeMac:
    """No block or live claim reserves the Mac."""

    kept_claims: int = 0


@dataclass(frozen=True)
class IdleReservation:
    cause: Literal["blocked", "claim_idle"]
    holder: str
    detail: str
    delivery: mac_test.MessageDelivery
    claims: tuple[mac_test.HeldClaim, ...] = ()
    words: hold_words.HoldWords | hold_words.WordsNotRecorded = hold_words.WordsNotRecorded()


IdleMac = FreeMac | IdleReservation


@dataclass(frozen=True)
class MacUnreachable:
    until: float


@dataclass(frozen=True)
class MacStateUnreadable:
    reason: str


@dataclass(frozen=True)
class FreshMacWork:
    probe_started_at: float


class NoFreshMacWork:
    """No fresh work observation exists for this host."""


NO_FRESH_MAC_WORK = NoFreshMacWork()


def fresh_work_on_host(paths: MacIdlePaths, claims: tuple[mac_test.HeldClaim, ...], host: str, now: float
                       ) -> FreshMacWork | NoFreshMacWork:
    from scripts.mac_test import claim_state, mac_test

    work = read_record(paths.mac_state / mac_test.MAC_WORK_OBSERVATIONS)
    if not work:
        return NO_FRESH_MAC_WORK
    stale = mac_idle_alert.read_idle_config().stale_seconds
    latest: float | None = None
    for claim in claims:
        observed = work.get(claim_state.pending_start_key(claim_state.claim_identity(claim.record)))
        if not isinstance(observed, dict):
            continue
        sample = cast(dict[str, object], observed)
        at_value = sample.get("observed_at")
        if sample.get("host") == host and mac_idle_alert.nonnegative_time(at_value):
            at = cast(float, at_value)
            if 0 <= now - at <= stale:
                latest = at if latest is None else max(at, latest)
    return FreshMacWork(probe_started_at=latest) if latest is not None else NO_FRESH_MAC_WORK


def mac_work(paths: MacIdlePaths, now: float, *, waiting_for_mac: bool = False
             ) -> LocalWorkOnMac | GitHubJobOnMac | IdleMac | MacUnreachable | MacStateUnreadable:
    """Read saved work before checking claim owners. Do not contact the Mac."""
    from scripts.mac_test import eligibility, mac_test

    try:
        claims = tuple(mac_test.read_claims(mac_test.StatePaths(paths.mac_state)))
        host = eligibility.read_target_settings().text("host") if claims else ""
        work = fresh_work_on_host(paths, claims, host, now) if claims else NO_FRESH_MAC_WORK
        live = tuple(claim for claim in claims
                     if claim.record.get("remote_host", host) == host and mac_test.run_holds_work(claim.record))
        block = mac_test.read_block(paths.mac_state / "block.json")
        if isinstance(work, NoFreshMacWork) and any("work_idle_since" not in claim.record for claim in live):
            return LocalWorkOnMac()
        if isinstance(block, mac_test.PendingMacBlock) and isinstance(block.waiting_on, mac_test.WaitingOnCiMacJob):
            return LocalWorkOnMac() if isinstance(work, FreshMacWork) else GitHubJobOnMac()
        retry = eligibility.read_retry_window(eligibility.retry_deadline_path(paths.mac_state), now)
        if isinstance(retry, eligibility.UnreadableBackoff):
            return MacStateUnreadable(retry.reason)
        if isinstance(retry, eligibility.RetryWindow) and (
                isinstance(work, NoFreshMacWork) or retry.written_at > work.probe_started_at):
            return MacUnreachable(retry.until)
        failure = eligibility.read_failed_probe(paths.mac_state, now)
        if isinstance(work, FreshMacWork) and (
                isinstance(failure, eligibility.NoFailedProbe) or failure.written_at <= work.probe_started_at):
            return LocalWorkOnMac()
        if isinstance(retry, eligibility.RetryWindow):
            return MacUnreachable(retry.until)
        if isinstance(failure, eligibility.NoFailedProbe):
            if not isinstance(block, mac_test.NoMacBlock):
                return IdleReservation("blocked", block.holder, block.reason, block.delivery, live, words=block.words)
            if live:
                claim = live[0].record
                holder = claim.get("holder_session", "")
                delivery = mac_test.RecordedSession(holder, holder) if holder else mac_test.HolderQueue("unknown")
                return IdleReservation("claim_idle", holder, claim["what"], delivery, live)
        if waiting_for_mac:
            config = mac_test.read_config()
            if config.ci_repo and isinstance(mac_test.ci_activity(config), mac_test.CiMacJobRunning):
                return GitHubJobOnMac()
        if isinstance(failure, eligibility.FailedProbe):
            return MacUnreachable(failure.until)
        return FreeMac(sum(mac_test.run_is_kept(claim.record) for claim in claims))
    except (OSError, ValueError, UnicodeError) as error:
        return MacStateUnreadable(str(error))


def with_disk_note(detail: str) -> str:
    """Add the Mac disk note to the saved detail."""
    return (detail + "; " if detail else "") + "Mac disk exclusion"


def live_state_agrees(saved: mac_idle_alert.SavedAlert, now: float) -> bool:
    """Compare the saved state, cause, block reason and block words with the live Mac state.

    The saved reading can be one sample old. In that time a block can end or a claim can start work.
    The live read uses only local files and never contacts the Mac.
    """
    from scripts.mac_test import eligibility

    paths = watch_paths()
    if (saved["state"] == "idle"
            and isinstance(eligibility.active_mirror_busy(paths.mac_state, now), eligibility.MirrorBusyBackoff)):
        return False
    live = mac_work(paths, now)
    if saved["state"] == "unreachable":
        return isinstance(live, MacUnreachable)
    if saved["cause"] in ("blocked", "claim_idle"):
        if not isinstance(live, IdleReservation) or live.cause != saved["cause"]:
            return False
        return live.cause != "blocked" or (
            saved["detail"] in (live.detail, with_disk_note(live.detail))
            and live.words == hold_words.read_words(saved))
    return isinstance(live, FreeMac)


def view_alert_line(now: float, zone: ZoneInfo,
                    *, block: mac_idle_alert.BlockText = mac_idle_alert.BlockText.SHOWN) -> str | None:
    """The saved alert line for a view; a Mac condition that the live state does not agree with is hidden."""
    from scripts.build_targets import target_config
    from scripts.mac_test import eligibility

    if target_config.live_machine_switched_off("mac"):
        return None
    paths = watch_paths()

    def mirror_busy_agrees(saved: mac_idle_alert.SavedMirrorBusy) -> bool:
        return (eligibility.active_mirror_busy(paths.mac_state, now)
                == eligibility.MirrorBusyBackoff(saved["repository"], saved["until"]))

    return mac_idle_alert.alert_line(mac_idle_alert.state_dir() / "alert.json", now, zone, block=block,
                                     live_agrees=lambda saved: live_state_agrees(saved, now),
                                     mirror_busy_agrees=mirror_busy_agrees)


def notify_outage(paths: MacIdlePaths, saved: mac_idle_alert.SavedAlert, now: float,
                  calls: tuple[VerifyCall, ...], live: dict[int, LiveProcess],
                  admission: AdmissionWaiters | AdmissionQueryFailed) -> bool:
    from scripts.lib.user_zone import user_zone

    if not switch.allowed(MAC_IDLE_ALERT):
        return True
    line = mac_idle_alert.alert_line(paths.state / "alert.json", now, user_zone())
    waiters = admission.waiters if isinstance(admission, AdmissionWaiters) else []
    text = (line or "") + "".join(
        f"\nRepo {display_field(call.repo)}; {call.kind} "
        + f"{display_field(call.package)}; pid {call.pid}; "
        + f"wait {call.local_reason or _waiting_evidence(call, live, waiters)}" for call in calls)
    return notify_build_queue(text, identity=OutageMessage(int(saved["since"]), now, outage_key(saved)))


def push_outage(saved: mac_idle_alert.SavedAlert, now: float) -> bool:
    """Send the unreachable phone push. The machine watch decides when it goes. A switched-off alert counts as sent."""
    from scripts.notify import push_texts
    from scripts.notify.push_catalog import waiting_tests

    if not switch.allowed(MAC_IDLE_ALERT):
        return True
    rendered = push_texts.render("mac_idle.unreachable",
        minutes=str(int((now - saved["since"]) // 60)), tests=waiting_tests(saved["waiting"]))
    since = str(int(saved["since"]))
    settings = mac_idle_alert.read_idle_config()
    window = outage_repeat_minutes(saved["since"], now, settings)
    return push_texts.send_user_push(
        rendered, sender="Mac idle watch", key=f"mac-idle-{since}", send_timeout_s=settings.send_timeout_s,
        clears_when=f"{SCRIPTS}/lib/py {SCRIPTS}/buildlog/mac_idle.py cleared --since {since}",
        options=("--repeat-minutes", f"{window:g}"))


def push_retired(saved: mac_idle_alert.SavedAlert, off: bool) -> bool:
    """Tell whether a sent unreachable push is over. The clear check uses this rule.

    The push is over when the Mac switch is off, when the Mac is not unreachable, or when no step waits.
    """
    return off or saved["state"] != "unreachable" or saved["waiting"] == 0


def record_case(call: VerifyCall, cause: str, action: str, wait: str, now: float) -> None:
    host = store.host_name()
    identity = hashlib.sha256(f"{host}:{call.call_id}:{cause}".encode()).hexdigest()
    store.append_line(store.host_file(host, now), {"kind": "mac_idle", "id": identity, "host": host,
        "at": store.utc_iso(now), "call_id": call.call_id, "pid": call.pid, "proc_start": call.start,
        "repo": call.repo, "package": call.package, "wait": wait, "cause": cause, "action": action})


def unit_labels_for(session_ids: Iterable[str], environment: Mapping[str, str]) -> dict[str, UnitLabels]:
    """Load holder labels when the watch needs them. Keep the test patch point."""
    from scripts.message import unit_labels

    return unit_labels.unit_labels_for(session_ids, environment)


def calls_past_wait_limit(paths: MacIdlePaths, calls: tuple[VerifyCall, ...], now: float,
                         alert_seconds: float) -> tuple[VerifyCall, ...]:
    path = paths.state / "wait_starts.json"
    previous = read_record(path)
    starts: dict[str, str] = {}
    ready: list[VerifyCall] = []
    for call in calls:
        identity = json.dumps([call.call_id, call.start])
        starts[identity] = str(previous.get(identity, call.updated))
        try:
            started = datetime.fromisoformat(starts[identity].replace("Z", "+00:00")).timestamp()
        except ValueError:
            ready.append(call)
            continue
        if now - started >= alert_seconds:
            ready.append(call)
    if starts != previous:
        write_record(path, starts)
    return tuple(ready)


def watch_once(paths: MacIdlePaths, now: float) -> None:
    """Save the one idle reading, notify its outage and repair free-Mac waits.

    An idle outage ends when a queue step works on the Mac, when no step waits, or when the Mac is off.
    An install hold with its own alert also ends it. A GitHub job keeps the outage.
    After a lost connection, the wait for the first idle message starts again.
    """
    from scripts.build_queue import mac_install_hold
    from scripts.mac_test import eligibility, mac_test

    with mac_test.lock_if_available(paths.state / "watch.lock") as acquired:
        if not acquired:
            return
        idle_file = paths.state / "idle.json"
        has_steps = any(step_record.record_directory().glob("*.json"))
        live: dict[int, LiveProcess] = {}
        all_calls = waiting_calls(paths, live) if has_steps else ()
        reading = mac_work(paths, now, waiting_for_mac=bool(all_calls))
        mirror_busy = eligibility.active_mirror_busy(paths.mac_state, now)
        settings = mac_idle_alert.read_idle_config()
        calls = calls_past_wait_limit(paths, all_calls, now, settings.alert_seconds)
        previous = mac_idle_alert.read_alert(paths.state / "alert.json")
        saved: mac_idle_alert.SavedAlert = {"version": 1, "written": now, "state": "busy", "since": 0.0, "changed": 0.0,
            "waiting": len(calls), "all_waiting": len(all_calls), "cause": "", "holder": "", "detail": "", "until": 0.0,
            "messaged": False}
        kept: mac_idle_alert.SavedAlert | None = None
        # The machine switch is the one switch: a Mac that is off gets no message (List 2531).
        switched_off = mac_test.machine_switched_off("mac")
        silent = switched_off or mac_install_hold.alerted_install_holds_mac(paths.admission)
        outage_ends = silent or not all_calls
        outage: mac_idle_alert.SavedAlert | None = None
        if isinstance(previous, dict):
            if "silent_at" in previous:
                saved["silent_at"] = min(previous["silent_at"], now)
            outage = previous.get("continuing_outage", previous)
            if outage["state"] != "idle":
                outage = None
            if (previous["state"] in ("unreachable", "unreadable")
                    and not isinstance(reading, MacUnreachable | MacStateUnreadable)
                    and (outage is None or not outage["messaged"])):
                saved["idle_recovered_at"] = now
            elif "idle_recovered_at" in previous:
                saved["idle_recovered_at"] = min(previous["idle_recovered_at"], now)
        if silent:
            saved["silent_at"] = now
        if isinstance(mirror_busy, eligibility.MirrorBusyBackoff):
            saved["mirror_busy"] = {"repository": mirror_busy.repository, "until": mirror_busy.until}
        if isinstance(reading, MacUnreachable | MacStateUnreadable):
            if (isinstance(previous, dict) and previous.get("since_first_failure") is True
                    and previous["state"] in ("unreachable", "unreadable")):
                kept = previous
            saved["since"] = kept["since"] if kept is not None else now
            saved["since_first_failure"] = True
            if isinstance(reading, MacUnreachable):
                saved["state"], saved["until"] = "unreachable", reading.until
            else:
                saved["state"], saved["detail"] = "unreadable", reading.reason
            if outage is not None and not outage_ends:
                saved["continuing_outage"] = outage
            elif not all_calls:
                # The outage ends in this pass, so the next idle outage needs its own message.
                saved["silent_at"] = now
        elif isinstance(reading, LocalWorkOnMac | GitHubJobOnMac) or "mirror_busy" in saved:
            if (isinstance(reading, GitHubJobOnMac) and "mirror_busy" not in saved
                    and outage is not None and not outage_ends):
                saved["continuing_outage"] = outage
            else:
                idle_file.unlink(missing_ok=True)
        else:
            idle = read_record(idle_file)
            since = idle.get("since")
            since = float(cast(float, since)) if mac_idle_alert.nonnegative_time(since) else now
            if since > now:
                since = now
            if isinstance(reading, IdleReservation) and reading.cause == "claim_idle":
                since = max(
                    mac_test.aware_timestamp(
                        claim.record.get("work_idle_since"), claim.path, "work_idle_since").timestamp()
                    for claim in reading.claims
                )
            elif isinstance(reading, IdleReservation):
                latest_idle = since
                for claim in reading.claims:
                    if mac_test.aware_timestamp(claim.record["since"], claim.path, "since").timestamp() < since:
                        work_idle_since = mac_test.aware_timestamp(
                            claim.record.get("work_idle_since"), claim.path, "work_idle_since").timestamp()
                        latest_idle = max(latest_idle, min(now, work_idle_since))
                since = latest_idle
            if outage is not None and int(outage["since"]) == int(since):
                kept = outage
            saved["since"] = since
            saved["state"] = "idle"
            if isinstance(reading, FreeMac):
                saved["cause"] = "free"
                saved["kept_claims"] = reading.kept_claims
                write_record(idle_file, {"since": since})
            else:
                saved["cause"], saved["detail"] = reading.cause, reading.detail
                if isinstance(reading.words, hold_words.HoldWords):
                    saved["words"] = hold_words.words_record(reading.words)
                owner = {"holder": reading.holder,
                         "session": reading.delivery.name if isinstance(reading.delivery, mac_test.RecordedSession) else None}
                if kept is not None and kept["cause"] == reading.cause and idle.get("owner") == owner:
                    saved["holder"] = kept["holder"]
                else:
                    labels = (unit_labels_for([reading.delivery.name], os.environ)
                              if isinstance(reading.delivery, mac_test.RecordedSession) else {})
                    label = labels.get(reading.delivery.name)
                    saved["holder"] = label.session if label is not None else reading.holder
                write_record(idle_file, {"since": since, "owner": owner})
        # A pass with only younger steps keeps the disk cause, so the outage does not change.
        cause_calls = calls or all_calls
        if any(call.local_reason == "disk" for call in cause_calls):
            # Disk is the cause only when no other step waits for the free Mac.
            if saved["cause"] == "free" and all(call.local_reason == "disk" for call in cause_calls):
                saved["cause"] = "disk"
            saved["detail"] = with_disk_note(saved["detail"])
        wait_start = mac_idle_alert.message_wait_start(saved)
        saved["changed"] = wait_start
        if saved["state"] == "idle" and outage_ends:
            saved["changed"] = now
        elif kept is not None:
            saved["changed"] = (kept["changed"]
                                if (kept["cause"], kept["holder"]) == (saved["cause"], saved["holder"]) else now)
            if outage_key(kept) == outage_key(saved):
                saved["messaged"] = kept["messaged"]
        write_record(paths.state / "alert.json", saved)
        if (switched_off or saved["state"] not in ("idle", "unreachable")
                or now - wait_start < settings.alert_seconds or not calls):
            return
        # Only wait evidence and repairs need the process ancestry.
        live = processes(paths.proc)
        admission = admission_waiters()
        if isinstance(admission, AdmissionQueryFailed):
            saved["admission_error"] = admission.reason
            print(f"Mac idle watch: admission query failed: {display_field(admission.reason)}",
                  file=sys.stderr)
            write_record(paths.state / "alert.json", saved)
        if not saved["messaged"]:
            # The sender owns delivery deduplication. Retry unconfirmed attempts.
            saved["messaged"] = notify_outage(paths, saved, now, calls, live, admission)
            write_record(paths.state / "alert.json", saved)
        if not isinstance(reading, FreeMac):
            return
        waiters = admission.waiters if isinstance(admission, AdmissionWaiters) else []
        for call in calls:
            if call.local_reason == "disk":
                continue
            case_file = call_path(paths, call.call_id).with_suffix(".cases")
            cases = read_record(case_file)
            wait = _waiting_evidence(call, live, waiters)
            children = [child for child in live.values() if belongs_to(child, call, live)]
            no_hook = any(
                "wait-local" in child.argv and "--leave-hook" not in child.argv for child in children)
            if wait == "memory":
                no_hook = no_hook or any(not child.environment.get("LINT_QUEUE_LEAVE_HOOK")
                    and any(row["pid"] == child.pid and row["start_time"] == child.start
                            for row in waiters) for child in children)
            cause, action = ("missing_leave_hook", "recorded") if no_hook else ("idle_with_waiter", "message_showrunner")
            if cases.get(cause) == "message_pending":
                if notify_repair(call, cause):
                    cases[cause] = "message_showrunner"
                    write_record(case_file, cases)
                continue
            if cause in cases:
                continue
            if action == "message_showrunner" and not notify_repair(call, cause):
                action = "message_pending"
            record_case(call, cause, action, wait, now)
            cases[cause] = action
            write_record(case_file, cases)


def main(args: list[str]) -> int:
    from scripts.mac_test import mac_test

    paths = watch_paths()
    if args[:2] == ["cleared", "--since"] and len(args) == 3:
        try:
            since = float(args[2])
        except ValueError:
            return 1
        if not math.isfinite(since):
            return 1
        # With no fresh saved alert, only the Mac switch off ends the push.
        off = mac_test.machine_switched_off("mac")
        saved = mac_idle_alert.read_alert(paths.state / "alert.json")
        try:
            freshness = mac_idle_alert.read_idle_config().stale_seconds
        except mac_idle_alert.MacIdleConfigError:
            return int(not off)
        if not isinstance(saved, dict) or time.time() - saved["written"] > freshness:
            return int(not off)
        return int(int(saved["since"]) == int(since) and not push_retired(saved, off))
    elif args == ["watch"]:
        watch_once(paths, time.time())
    else:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
