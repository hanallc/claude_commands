"""Save the Mac idle reading, message builds about its outage and repair known waits.

The machine watch reads the saved reading and sends the phone push.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections.abc import Iterable, Mapping
import fcntl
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
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict, cast

from scripts.alerts import switch
from scripts.buildlog import store
from scripts.lib import operation_deadline
from scripts.lib.display_text import display_field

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


def call_path(state: Path, call_id: str) -> Path:
    return state / "calls" / (hashlib.sha256(call_id.encode()).hexdigest() + ".json")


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


@dataclass(frozen=True)
class AdmissionBusy:
    """The service has not reached the status request."""


def admission_waiters() -> AdmissionWaiters | AdmissionQueryFailed | AdmissionBusy:
    from scripts.build_queue import admission_client, admission_protocol

    try:
        return AdmissionWaiters([row for _, row in admission_client.view().ordered])
    except admission_client.AdmissionServiceBusy:
        return AdmissionBusy()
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
        if (call.call_id in child.argv and any(Path(word).name == "local_release_wait.py" for word in child.argv)):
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


@dataclass(frozen=True)
class RepairMessage:
    """One repair message for the waiting calls."""

    key: str = ""


REPAIR_MESSAGE = RepairMessage()


def outage_repeat_minutes(since: float, now: float, settings: mac_idle_alert.MacIdleConfig) -> float:
    """Keep a retry inside the sender's window even after a long watch interruption."""
    return max(settings.repeat_minutes, (now - since + settings.alert_seconds) / 60)


def notify_showrunner(text: str, *, identity: OutageMessage | RepairMessage = REPAIR_MESSAGE) -> bool:
    from scripts.lib.process_failure import failure_detail
    from scripts.message import send_budget, send_result, session_send

    try:
        result = subprocess.run([str(SCRIPTS / "lib/py"), str(SCRIPTS / "production/showrunners.py"), "address", "builds"],
                                capture_output=True, text=True,
                                timeout=operation_deadline.remaining(send_budget.seconds()), check=False)
        address = result.stdout.strip()
        if result.returncode != 0 or not address:
            raise ValueError("builds showrunner has no address")
        command = session_send.send_argv("--to", address, "--from", "Mac idle watch", "--text", text)
        if isinstance(identity, OutageMessage):
            window = outage_repeat_minutes(identity.since, identity.now, mac_idle_alert.read_idle_config())
            command.extend(["--key", identity.key, "--repeat-minutes", str(window),
                            "--recipient-key", "showrunner:builds"])
        elif identity.key:
            command.extend(["--key", identity.key, "--once-per-key", "--recipient-key", "showrunner:builds"])
        sent = subprocess.run(command, capture_output=True, text=True,
                              timeout=operation_deadline.remaining(send_budget.seconds()), check=False)
        if isinstance(identity, OutageMessage) and sent.returncode in (0, 1):
            return True
        confirmation = send_result.send_outcome(sent.returncode, sent.stdout)
        if isinstance(confirmation, send_result.ConfirmedSendOutcome):
            outcome = confirmation.header.outcome
            if outcome in ("sent", "queued", "kept") or (
                    isinstance(identity, RepairMessage) and identity.key and outcome == "skipped"
                    and confirmation.header.detail == "the earlier copy has durable acceptance"):
                return True
        reason = failure_detail(sent)
    except (TimeoutError, subprocess.TimeoutExpired):
        reason = "send time limit reached"
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        reason = str(error)
    print(f"Mac idle watch: showrunner message failed: {display_field(reason)}", file=sys.stderr)
    return False


# The Mac idle row on the Alerts page (scripts/alerts/registry.py).
MAC_IDLE_ALERT = 3
REPAIR_CAUSE = "idle_with_waiter"


def repair_message(call: VerifyCall, cause: str) -> str:
    return (f"Mac idle watch: {cause}\nRepo {call.repo}; call {call.call_id}; "
            + f"verify.sh {call.kind} {call.package}, pid {call.pid}. The Mac has no claim for at least "
            + f"{mac_idle_alert.read_idle_config().alert_seconds:g} seconds. "
            + "The call is still waiting on natedev. Check its wait and Mac result.")


@dataclass(frozen=True)
class NatedevJobOnMac:
    """A local or CI job is working on the Mac."""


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


IdleMac = FreeMac | IdleReservation


@dataclass(frozen=True)
class MacUnreachable:
    until: float


@dataclass(frozen=True)
class MacStateUnreadable:
    reason: str


def mac_work(paths: MacIdlePaths, now: float, *, waiting_for_mac: bool = False
             ) -> NatedevJobOnMac | IdleMac | MacUnreachable | MacStateUnreadable:
    """Use the claim owner's live rule and its saved work reading; never contact the Mac."""
    from scripts.mac_test import mac_test

    try:
        claims = tuple(mac_test.read_claims(mac_test.StatePaths(paths.mac_state)))
        live = tuple(claim for claim in claims
                     if mac_test.run_holds_work(claim.record))
        block = mac_test.read_block(paths.mac_state / "block.json")
        if (any("work_idle_since" not in claim.record for claim in live)
                or isinstance(block, mac_test.PendingMacBlock)
                and isinstance(block.waiting_on, mac_test.WaitingOnCiMacJob)):
            return NatedevJobOnMac()
        try:
            until = float((paths.mac_state / "unreachable_until").read_text())
        except FileNotFoundError:
            until = 0.0
        if not math.isfinite(until):
            return MacStateUnreadable("unreachable_until is not finite")
        if until > now:
            return MacUnreachable(until)
        failed_probe = (paths.mac_state / "failed_probe").exists()
        if not failed_probe:
            if not isinstance(block, mac_test.NoMacBlock):
                return IdleReservation("blocked", block.holder, block.reason, block.delivery, live)
            if live:
                claim = live[0].record
                holder = claim.get("holder_session", "")
                delivery = mac_test.RecordedSession(holder, holder) if holder else mac_test.HolderQueue("unknown")
                return IdleReservation("claim_idle", holder, claim["what"], delivery, live)
        if waiting_for_mac:
            config = mac_test.read_config()
            if config.ci_repo and isinstance(mac_test.ci_activity(config), mac_test.CiMacJobRunning):
                return NatedevJobOnMac()
        if failed_probe:
            return MacUnreachable(until)
        return FreeMac(sum(mac_test.run_is_kept(claim.record) for claim in claims))
    except (OSError, ValueError, UnicodeError) as error:
        return MacStateUnreadable(str(error))


def live_state_agrees(saved: mac_idle_alert.SavedAlert, now: float) -> bool:
    """Compare the saved state and cause with the live Mac state.

    The saved reading can be one sample old. In that time a block can end or a claim can start work.
    The live read uses only local files and never contacts the Mac.
    """
    live = mac_work(watch_paths(), now)
    if saved["state"] == "unreachable":
        return isinstance(live, MacUnreachable)
    if saved["cause"] in ("blocked", "claim_idle"):
        return isinstance(live, IdleReservation) and live.cause == saved["cause"]
    return isinstance(live, FreeMac)


def view_alert_line(now: float, zone: ZoneInfo,
                    *, block: mac_idle_alert.BlockText = mac_idle_alert.BlockText.SHOWN) -> str | None:
    """The saved alert line for a view; a Mac condition that the live state does not agree with is hidden."""
    return mac_idle_alert.alert_line(mac_idle_alert.state_dir() / "alert.json", now, zone, block=block,
                                     live_agrees=lambda saved: live_state_agrees(saved, now))


class WaitingNotice(TypedDict):
    call_id: str
    pid: int
    start: str
    repo: str
    package: str
    kind: str
    wait: str
    repair: bool


class NoticePass(TypedDict):
    written: float
    deadline: float
    calls: list[WaitingNotice]


class RepairAttempt(TypedDict):
    key: str
    written: float
    calls: list[str]
    accepted: bool


class NoticeResult(TypedDict):
    outage: NotRequired[str]
    repair: NotRequired[RepairAttempt]
    accepted_calls: NotRequired[list[str]]


def _notice_result(state: Path) -> NoticeResult:
    return cast(NoticeResult, cast(object, read_record(state / "notice-result.json")))


def _notice_identity(call: WaitingNotice) -> str:
    return json.dumps([call["call_id"], call["pid"], call["start"]])


def _repair_key(calls: Iterable[str]) -> str:
    return "mac-idle-repair-" + hashlib.sha256(json.dumps(sorted(calls)).encode()).hexdigest()


def _accepted_repairs(result: NoticeResult) -> set[str]:
    accepted = set(result.get("accepted_calls", []))
    repair = result.get("repair")
    if repair is not None and repair["accepted"]:
        accepted.update(repair["calls"])
    return accepted


def notify_outage(saved: mac_idle_alert.SavedAlert, calls: list[WaitingNotice]) -> bool:
    from scripts.lib.user_zone import user_zone

    if not switch.allowed(MAC_IDLE_ALERT):
        return True
    now = saved["written"]
    line = mac_idle_alert.saved_alert_line(saved, now, user_zone())
    text = (line or "") + "".join(
        f"\nRepo {display_field(call['repo'])}; {call['kind']} "
        + f"{display_field(call['package'])}; pid {call['pid']}; wait {call['wait']}" for call in calls)
    return notify_showrunner(text, identity=OutageMessage(int(saved["since"]), now, outage_key(saved)))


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


def mac_off_on_purpose() -> bool:
    """Tell whether the user turned the Mac off: a Mac block, offload=off or enabled.mac=off."""
    from scripts.mac_test import mac_test

    return isinstance(mac_test.machine_off_on_purpose("mac"), mac_test.OffOnPurpose)


def push_retired(saved: mac_idle_alert.SavedAlert, off: bool) -> bool:
    """Tell whether a sent unreachable push is over. The clear check uses this rule.

    The push is over when the user turned the Mac off, when the Mac is not unreachable, or when no step waits.
    """
    return off or saved["state"] != "unreachable" or saved["waiting"] == 0


def record_case(call: VerifyCall, cause: str, action: str, wait: str, now: float,
                *, delivery_key: str = "") -> None:
    from scripts.buildlog.record import append_row_once

    host = store.host_name()
    fields = f"{host}:{call.call_id}:{cause}"
    if delivery_key:
        fields += f":{delivery_key}"
    identity = hashlib.sha256(fields.encode()).hexdigest()
    _ = append_row_once(store.host_file(host, now), {"kind": "mac_idle", "id": identity, "host": host,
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


def start_notifications(state: Path, timeout: float) -> None:
    """Start a service that can continue after the sample ends."""
    overrides = [f"--setenv={name}={os.environ[name]}" for name in ("CONF_DIR", "PATH", "VERIFY_STEPS_DIR", "VERIFY_PROC_ROOT")
                 if name in os.environ]
    try:
        result = subprocess.run(
            ["systemd-run", "--user", "--no-block", "--collect", "--quiet", *overrides,
             str(SCRIPTS / "lib/py"), str(SCRIPTS / "buildlog/mac_idle.py"), "notify", str(state.absolute())],
            capture_output=True, text=True, timeout=min(timeout, 1.0), check=False)
        if result.returncode:
            print(f"Mac idle watch: cannot start the sender: {display_field(result.stderr)}", file=sys.stderr)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"Mac idle watch: cannot start the sender: {display_field(str(error))}", file=sys.stderr)


def _notice_still_waits(call: WaitingNotice) -> bool:
    record = step_record.read(call["call_id"])
    if not isinstance(record, step_record.StepRecord) or (record.pid, record.proc_start) != (call["pid"], call["start"]):
        return False
    disk = bool(record.mac_disk_exclusions) or (
        isinstance(record.runs_on, step_record.NatedevOnly) and record.runs_on.reason == "disk")
    waiting = record.state in (step_record.StepState.WAITING_HOLD, step_record.StepState.WAITING_MAC)
    if call["wait"] == "disk":
        return disk and (waiting or record.state == step_record.StepState.ON_NATEDEV)
    return waiting and not disk and step_record.mac_eligible(record)


def _repair_receipt(key: str) -> bool:
    from scripts.message import send_budget, send_result, session_send

    try:
        reply = subprocess.run(session_send.send_argv("once-receipt", key), capture_output=True, text=True,
                               timeout=operation_deadline.remaining(send_budget.seconds()), check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    outcome = send_result.send_outcome(reply.returncode, reply.stdout)
    return (isinstance(outcome, send_result.ConfirmedSendOutcome) and outcome.header.outcome == "skipped"
            and outcome.header.detail == "the earlier copy has durable acceptance")


def _send_repairs(batch: NoticePass, result: NoticeResult, result_file: Path) -> None:
    previous = result.get("repair")
    if previous is not None and previous["written"] == batch["written"]:
        return
    current = {_notice_identity(call): call for call in batch["calls"]}
    accepted = _accepted_repairs(result)
    candidates = {name: call for name, call in current.items()
                  if name not in accepted and call["repair"] and _notice_still_waits(call)}
    if not candidates:
        return

    key = _repair_key(candidates)
    if previous is not None and not previous["accepted"] and set(previous["calls"]) & candidates.keys():
        if set(previous["calls"]) == candidates.keys():
            key = previous["key"]
        elif _repair_receipt(previous["key"]):
            accepted.update(previous["calls"])
            candidates = {name: call for name, call in candidates.items() if name not in accepted}
            if not candidates:
                previous["accepted"] = True
                write_record(result_file, result)
                return
            key = _repair_key(candidates)
    attempt = RepairAttempt(key=key, written=batch["written"], calls=list(candidates), accepted=False)
    result["repair"] = attempt
    result["accepted_calls"] = sorted(accepted.intersection(current))
    write_record(result_file, result)
    calls = [VerifyCall(row["call_id"], row["pid"], row["start"], row["repo"], row["package"], kind=row["kind"])
             for row in candidates.values()]
    if not switch.allowed(MAC_IDLE_ALERT) or notify_showrunner(
            "\n".join(repair_message(call, REPAIR_CAUSE) for call in calls), identity=RepairMessage(key)):
        attempt["accepted"] = True
        write_record(result_file, result)


def deliver_notifications(state: Path) -> None:
    """Send the notices and save the results for the next sample."""
    alert_file = state / "alert.json"
    result_file = state / "notice-result.json"
    with (state / "notices.lock").open("a+") as sender:
        try:
            fcntl.flock(sender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        batch = cast(NoticePass, cast(object, read_record(state / "notices.json")))
        saved = mac_idle_alert.read_alert(alert_file)
        if not isinstance(saved, dict) or saved["written"] != batch.get("written"):
            return
        result = _notice_result(state)
        key = outage_key(saved)
        with operation_deadline.within(batch["deadline"]):
            if not saved["messaged"] and result.get("outage") != key and time.monotonic() < batch["deadline"]:
                waiting = [call for call in batch["calls"] if _notice_still_waits(call)]
                if waiting and notify_outage({**saved, "waiting": len(waiting)}, waiting):
                    result["outage"] = key
                    write_record(result_file, result)
            current = mac_idle_alert.read_alert(alert_file)
            if (isinstance(current, dict) and outage_key(current) == key and current["cause"] == "free"
                    and current["waiting"] > 0 and not current.get("admission_busy")
                    and time.monotonic() < batch["deadline"]):
                _send_repairs(batch, result, result_file)


@dataclass(frozen=True)
class IdleCase:
    call: VerifyCall
    wait: str
    cause: Literal["missing_leave_hook", "idle_with_waiter"]
    action: Literal["recorded", "message_pending", "message_showrunner"]
    delivery_key: str = ""


def _save_cases(state: Path, cases: list[IdleCase], now: float) -> None:
    if not cases:
        return
    with (state / "audit.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for case in cases:
            path = call_path(state, case.call.call_id).with_suffix(".cases")
            saved = read_record(path)
            existing = saved.get(case.cause)
            if not existing or (case.cause == REPAIR_CAUSE and saved.get("repair_unlogged", False)):
                # Preserve the event time and key if the sample stops after the append.
                at_field = f"{case.cause}_at"
                at = saved.get(at_field)
                key = saved.get("repair_delivery_key")
                delivery_key = key if isinstance(key, str) else case.delivery_key
                if not isinstance(at, (float, int)):
                    at = now
                    saved[at_field] = at
                    if case.delivery_key:
                        saved["repair_delivery_key"] = case.delivery_key
                    write_record(path, saved)
                record_case(case.call, case.cause, case.action, case.wait, at,
                            delivery_key=delivery_key if case.delivery_key else "")
                if case.cause == REPAIR_CAUSE:
                    _ = saved.pop("repair_unlogged", None)
            elif existing != "message_pending" or case.action != "message_showrunner":
                continue
            saved[case.cause] = case.action
            write_record(path, saved)


def watch_once(paths: MacIdlePaths, now: float) -> None:
    """Save the idle reading and schedule its messages."""
    from scripts.mac_test import mac_test

    paths.state.mkdir(parents=True, exist_ok=True)
    with (paths.state / "watch.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        idle_file = paths.state / "idle.json"
        has_steps = any(step_record.record_directory().glob("*.json"))
        live: dict[int, LiveProcess] = {}
        calls = waiting_calls(paths, live) if has_steps else ()
        reading = mac_work(paths, now, waiting_for_mac=bool(calls))
        settings = mac_idle_alert.read_idle_config()
        calls = calls_past_wait_limit(paths, calls, now, settings.alert_seconds)
        previous = mac_idle_alert.read_alert(paths.state / "alert.json")
        saved: mac_idle_alert.SavedAlert = {"version": 1, "written": now, "state": "busy", "since": 0.0, "changed": 0.0,
            "waiting": len(calls), "cause": "", "holder": "", "detail": "", "until": 0.0,
            "messaged": False}
        kept: mac_idle_alert.SavedAlert | None = None
        if isinstance(reading, NatedevJobOnMac):
            idle_file.unlink(missing_ok=True)
        else:
            idle = read_record(idle_file)
            since = idle.get("since")
            since = float(cast(float, since)) if mac_idle_alert.nonnegative_time(since) else now
            if since > now:
                since = now
            if isinstance(reading, IdleReservation):
                latest_idle = since
                for claim in reading.claims:
                    if mac_test.aware_timestamp(claim.record["since"], claim.path, "since").timestamp() < since:
                        work_idle_since = mac_test.aware_timestamp(
                            claim.record.get("work_idle_since"), claim.path, "work_idle_since").timestamp()
                        latest_idle = max(latest_idle, min(now, work_idle_since))
                since = latest_idle
            kept = previous if isinstance(previous, dict) and int(previous["since"]) == int(since) else None
            saved["since"] = since
            if isinstance(reading, MacStateUnreadable):
                saved["state"], saved["detail"] = "unreadable", reading.reason
            elif isinstance(reading, MacUnreachable):
                saved["state"], saved["until"] = "unreachable", reading.until
                write_record(idle_file, {"since": since})
            else:
                saved["state"] = "idle"
                if isinstance(reading, FreeMac):
                    saved["cause"] = "free"
                    saved["kept_claims"] = reading.kept_claims
                    write_record(idle_file, {"since": since})
                else:
                    saved["cause"], saved["detail"] = reading.cause, reading.detail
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
        if any(call.local_reason == "disk" for call in calls):
            # Disk is the cause only when no other step waits for the free Mac.
            if saved["cause"] == "free" and all(call.local_reason == "disk" for call in calls):
                saved["cause"] = "disk"
            saved["detail"] = (saved["detail"] + "; " if saved["detail"] else "") + "Mac disk exclusion"
        saved["changed"] = saved["since"]
        if kept is not None:
            saved["changed"] = (kept["changed"]
                                if (kept["cause"], kept["holder"]) == (saved["cause"], saved["holder"]) else now)
            if outage_key(kept) == outage_key(saved):
                saved["messaged"] = kept["messaged"]
        result = _notice_result(paths.state)
        if result.get("outage") == outage_key(saved):
            saved["messaged"] = True
        write_record(paths.state / "alert.json", saved)
        if (not isinstance(reading, IdleMac | MacUnreachable)
                or now - saved["since"] < settings.alert_seconds or not calls):
            return
        # Only wait evidence and repairs need the process ancestry.
        live = processes(paths.proc)
        admission = admission_waiters()
        if isinstance(admission, AdmissionQueryFailed):
            saved["admission_error"] = admission.reason
            print(f"Mac idle watch: admission query failed: {display_field(admission.reason)}",
                  file=sys.stderr)
            write_record(paths.state / "alert.json", saved)
        elif isinstance(admission, AdmissionBusy):
            saved["admission_busy"] = True
            print(f"Mac idle watch: {mac_idle_alert.ADMISSION_BUSY_TEXT}", file=sys.stderr)
            write_record(paths.state / "alert.json", saved)
        waiters = admission.waiters if isinstance(admission, AdmissionWaiters) else []
        notices: list[WaitingNotice] = []
        missing_hooks: list[IdleCase] = []
        repair_cases: list[tuple[VerifyCall, str, str]] = []
        accepted = _accepted_repairs(result)
        for call in calls:
            wait = call.local_reason or _waiting_evidence(call, live, waiters)
            notice = WaitingNotice(call_id=call.call_id, pid=call.pid, start=call.start, repo=call.repo,
                                   package=call.package, kind=call.kind, wait=wait, repair=False)
            if isinstance(reading, FreeMac) and call.local_reason != "disk" and not isinstance(admission, AdmissionBusy):
                case_file = call_path(paths.state, call.call_id).with_suffix(".cases")
                cases = read_record(case_file)
                children = [child for child in live.values() if belongs_to(child, call, live)]
                no_hook = any("wait-local" in child.argv and "--leave-hook" not in child.argv for child in children)
                if wait == "memory":
                    no_hook = no_hook or any(not child.environment.get("LINT_QUEUE_LEAVE_HOOK")
                        and any(row["pid"] == child.pid and row["start_time"] == child.start
                                for row in waiters) for child in children)
                if no_hook:
                    if "missing_leave_hook" not in cases:
                        missing_hooks.append(IdleCase(call, wait, "missing_leave_hook", "recorded"))
                else:
                    identity = _notice_identity(notice)
                    repair_cases.append((call, wait, identity))
                    notice["repair"] = cases.get(REPAIR_CAUSE, "message_pending") == "message_pending" and identity not in accepted
            notices.append(notice)
        if not saved["messaged"] or any(row["repair"] for row in notices):
            batch = NoticePass(written=now, deadline=time.monotonic() + settings.send_timeout_s, calls=notices)
            write_record(paths.state / "notices.json", batch)
            start_notifications(paths.state, settings.send_timeout_s)
            result = _notice_result(paths.state)
            if not saved["messaged"] and result.get("outage") == outage_key(saved):
                saved["messaged"] = True
                write_record(paths.state / "alert.json", saved)
    accepted.update(_accepted_repairs(result))
    delivery_key = _repair_key(_notice_identity(notice) for notice in notices if notice["repair"])
    attempt = result.get("repair")
    _save_cases(paths.state, missing_hooks + [
        IdleCase(call, wait, REPAIR_CAUSE, "message_showrunner" if identity in accepted else "message_pending",
                 attempt["key"] if attempt is not None and identity in attempt["calls"] else delivery_key)
        for call, wait, identity in repair_cases
    ], now)


def main(args: list[str]) -> int:
    paths = watch_paths()
    if args[:2] == ["cleared", "--since"] and len(args) == 3:
        try:
            since = float(args[2])
        except ValueError:
            return 1
        if not math.isfinite(since):
            return 1
        # With no fresh saved alert, only a Mac that the user turned off ends the push.
        off = mac_off_on_purpose()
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
    elif len(args) == 2 and args[0] == "notify":
        deliver_notifications(Path(args[1]))
    else:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
