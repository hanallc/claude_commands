"""One watch for every build machine: one notice when a machine runs no work for too long.

A machine whose switch enabled.<machine> is on sends one notice when, for longer than its notice time, it is
unusable or steps wait for it and it runs none. Nate gets a phone push only when a natedev, Mac or mac-linux machine does not
answer: only he can repair that. Every other notice is a session message to bob and the builds showrunner.
`buildlog sample` runs `watch_once` each minute on natedev.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import fcntl
import math
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, cast
from uuid import uuid4

from scripts.alerts import switch
from scripts.buildlog import mac_idle, mac_idle_alert, store
from scripts.lib import conf
from scripts.lib.display_text import display_field

if TYPE_CHECKING:
    from scripts.aws_target.aws_page import LaunchesRefused, LaunchesWorking, NoLaunchEvidence
    from scripts.build_queue.placement import CandidateEligibility
    from scripts.build_targets.execution_transport import ExecutionTransport
    from scripts.build_targets.target_config import RegisteredTarget, ScalerTarget, Target
    from scripts.direct.step_record import StepRecord
    from scripts.mac_test.claim_state import ActiveMacBlock, PendingMacBlock, Showrunner

SCRIPTS = Path(__file__).resolve().parents[1]
SENDER = "Machine watch"
UNREACHABLE_TEXT = "machine_watch.unreachable"
SESSION_RECEIVERS = ("bob", "builds")
"""Bob and the builds showrunner repair a machine that takes no work. The receivers are code, not configuration."""


@dataclass(frozen=True)
class WatchPaths:
    state: Path
    mac: mac_idle.MacIdlePaths


def state_dir() -> Path:
    return Path(os.environ.get("MACHINE_WATCH_STATE_DIR", str(store.root().parent / "machine-watch"))).expanduser()


def watch_paths() -> WatchPaths:
    return WatchPaths(state_dir(), mac_idle.watch_paths())


@dataclass(frozen=True)
class Unusable:
    """Builds cannot use the machine: it does not answer, or a fixed exclusion refuses every step."""

    reason: str


@dataclass(frozen=True)
class StepsWait:
    """Steps wait for the machine, and it runs none."""

    count: int


@dataclass(frozen=True)
class UnreachableMacAlert:
    """The Mac idle watch saved an unreachable reading while steps wait. Its push keeps its own text and key."""

    alert: mac_idle_alert.SavedAlert


@dataclass(frozen=True)
class FirstSeen:
    """The reading has no start time of its own, so the outage starts when the watch first sees it."""


FIRST_SEEN = FirstSeen()


@dataclass(frozen=True)
class Outage:
    cause: Unusable | StepsWait | UnreachableMacAlert
    since: float | FirstSeen


@dataclass(frozen=True)
class NoOutage:
    """The machine runs work, or nothing waits for it."""


NO_OUTAGE = NoOutage()


@dataclass(frozen=True)
class NoChange:
    """The reading cannot end or start an outage, so the saved state stays."""


NO_CHANGE = NoChange()


Reading = Outage | NoOutage | NoChange


@dataclass(frozen=True)
class NoFreshAlert:
    """The Mac idle watch saved no reading, or its reading is older than stale_seconds."""


NO_FRESH_ALERT = NoFreshAlert()


@dataclass(frozen=True)
class Usable:
    """No fixed cause stops builds from using the machine."""


USABLE = Usable()


@dataclass(frozen=True)
class LocalMachine:
    """The watch runs on the machine, so no transport reaches it."""


LOCAL_MACHINE = LocalMachine()


@dataclass(frozen=True)
class ScalerMachine:
    """The cloud gate starts a new box for each run, so no transport reaches it. Bob repairs it."""


SCALER_MACHINE = ScalerMachine()
type Transport = ExecutionTransport | LocalMachine | ScalerMachine


class NoticeKind(StrEnum):
    """How a notice goes. A change of kind starts a new outage, so its receivers get their own notice."""

    PUSH = "push"
    MESSAGE = "message"


class SavedNotice(TypedDict):
    since: float
    sent: bool
    kind: NoticeKind


class SavedBlockNotice(TypedDict):
    since: float
    sent: list[str]


@dataclass(frozen=True)
class NoSavedNotice:
    """The file is missing or unreadable. One more notice can then go for the same outage."""


NO_SAVED_NOTICE = NoSavedNotice()


def read_notice(path: Path) -> SavedNotice | NoSavedNotice:
    row = mac_idle.read_record(path)
    since, sent, kind = row.get("since"), row.get("sent"), row.get("kind")
    if not mac_idle_alert.nonnegative_time(since) or type(sent) is not bool or kind not in list(NoticeKind):
        return NO_SAVED_NOTICE
    return {"since": float(cast(float, since)), "sent": sent, "kind": NoticeKind(cast(str, kind))}


def read_block_notice(path: Path) -> SavedBlockNotice | NoSavedNotice:
    row = mac_idle.read_record(path)
    since, sent = row.get("since"), row.get("sent")
    if (not mac_idle_alert.nonnegative_time(since) or not isinstance(sent, list)
            or not all(isinstance(name, str) for name in cast(list[object], sent))):
        return NO_SAVED_NOTICE
    return {"since": float(cast(float, since)), "sent": cast(list[str], sent)}


def notice_seconds(machine: str, settings: conf.ConfigRead) -> float:
    """Read the machine key, else the key for all machines.

    The last part of the key names the watched machine, not the host that reads the file, so the reads skip the
    conf host level.
    """
    ignored = conf.HostOverride.IGNORED
    every_machine = settings.value("excluded_notice_seconds", conf.positive_whole_seconds, host_override=ignored)
    return settings.value(f"excluded_notice_seconds.{machine}", conf.positive_whole_seconds, default=every_machine,
                          host_override=ignored)


def machines() -> tuple[RegisteredTarget, ...]:
    """Every registered target, the pinned targets and the cloud gate scaler included (List 948)."""
    from scripts.build_targets import target_config

    configuration = conf.read("build_targets")
    found: list[RegisteredTarget] = list(target_config.read_registered_targets(
        purpose=target_config.RegistryRead.PLACEMENT, configuration=configuration))
    for name in target_config.pinned_target_names(configuration):
        if all(target.name != name for target in found):
            found.extend(target_config.read_targets(selected=name, purpose=target_config.RegistryRead.PLACEMENT,
                                                    configuration=configuration))
    return tuple(found)


def transport_for(target: RegisteredTarget) -> Transport:
    from scripts.aws_target import hana_placement
    from scripts.build_targets.target_config import ScalerTarget, SshTarget

    if isinstance(target, ScalerTarget):
        return SCALER_MACHINE
    return hana_placement.read_execution_transport(target) if isinstance(target, SshTarget) else LOCAL_MACHINE


def nate_repairs(transport: Transport) -> bool:
    """Nate repairs a local or plain SSH machine that does not answer. Bob repairs a Hana or cloud gate machine."""
    from scripts.build_targets.execution_transport import HanaGpuNextestTransport

    return not isinstance(transport, HanaGpuNextestTransport | ScalerMachine)


def launch_evidence() -> NoLaunchEvidence | LaunchesWorking | LaunchesRefused:
    """Read the AWS launch evidence as the AWS page does. The read takes every row, about 90 ms on natedev."""
    from scripts.aws_target import aws_page, ledger
    from scripts.build_targets.target_config import ssh_target_state_directory

    return aws_page.launch_evidence(ledger.all_gate_launches(ssh_target_state_directory("aws")))


def refused_credential() -> Outage | Usable:
    """Use the launch evidence of the AWS page. A credential refusal makes the GPU route unusable.

    The run of refusals starts at its oldest refusal after the newest good launch, so a run that is older than the
    notice time sends its notice at once. Only a credential code or BLOCKED counts as the newest refusal: another
    code, such as a service error, can end by itself. The read takes every row, as the page does, because a fallback
    row counts only when no row anywhere requested its attempt.
    """
    from scripts.aws_target import aws_page

    evidence = launch_evidence()
    if evidence["kind"] != "refused" or evidence["code"] not in aws_page.LAUNCH_REFUSAL_REASONS:
        return USABLE
    return Outage(Unusable(evidence["reason"]), evidence["first_at"])


def _guest_failure_pending() -> bool:
    """Keep a failed probe visible after its retry window expires."""
    from scripts.mac_test import eligibility

    backoff = eligibility.backoff_path(eligibility.MAC_LINUX_TARGET)
    for path in (backoff, backoff.with_name("failed_probe")):
        try:
            _ = path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return True
        return True
    return False


@dataclass(frozen=True)
class _FreshGuestAnswer:
    at: float


@dataclass(frozen=True)
class _NoFreshGuestAnswer:
    """The watch has no saved guest answer after the outage started."""


def _guest_answer_after(since: float) -> _FreshGuestAnswer | _NoFreshGuestAnswer:
    from scripts.mac_test import eligibility

    path = eligibility.backoff_path(eligibility.MAC_LINUX_TARGET).with_name("last_probe_answer")
    try:
        answered = float(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _NoFreshGuestAnswer()
    if math.isfinite(answered) and answered > since:
        return _FreshGuestAnswer(answered)
    return _NoFreshGuestAnswer()


def _probe_idle_guest(settings: conf.ConfigRead, now: float) -> None:
    """Ask the guest for an answer when the queue has no guest work to check."""
    from scripts.build_queue import admission_protocol, queue_snapshot
    from scripts.build_targets import mac_linux
    from scripts.mac_test import eligibility

    guest = eligibility.MAC_LINUX_TARGET
    if not isinstance(eligibility.read_backoff(now, guest, strict=True), eligibility.NoBackoff):
        return
    try:
        published = queue_snapshot.read_view_snapshot(store.root() / "admission")
    except admission_protocol.AdmissionUnavailable:
        return
    view = published.reading.view
    if (any(step.assignment_target == guest for step in view.running)
            or any(guest in step.placement_targets for step in view.waiting)):
        return
    try:
        guest_settings = mac_linux.read_settings(settings)
        if time.time() <= published.fresh_until:
            _ = mac_linux.read_guest_main(guest_settings, wait_limit_seconds=mac_linux.GUEST_REF_TIMEOUT_SECONDS,
                                         placement_probe=True, wait_for_result_lock=False)
    except (mac_linux.GuestUnavailable, OSError, ValueError, subprocess.SubprocessError):
        return


def unusable(target: Target, transport: Transport) -> Outage | Usable:
    """Only a fixed cause counts: a refused GPU setup, a refused key, or an unreachable SSH target."""
    from scripts.aws_target import hana_placement
    from scripts.build_targets import targets
    from scripts.build_targets.execution_transport import HanaGpuNextestTransport
    from scripts.build_targets.target_config import SshTarget
    from scripts.mac_test.eligibility import MAC_LINUX_TARGET

    if not isinstance(target, SshTarget):
        return USABLE
    if isinstance(transport, HanaGpuNextestTransport):
        setup = hana_placement.gpu_setup(transport)
        if isinstance(setup, hana_placement.HanaStepRefused):
            return Outage(Unusable(setup.reason), FIRST_SEEN)
        refused = refused_credential()
        if isinstance(refused, Outage):
            return refused
    state = targets.ssh_target_state(target)
    if isinstance(state, targets.Unreachable):
        return Outage(Unusable(f"Builds could not connect to it ({state.reason})"), FIRST_SEEN)
    if target.name == MAC_LINUX_TARGET and _guest_failure_pending():
        return Outage(Unusable("Builds could not connect to it (last probe failed)"), FIRST_SEEN)
    return USABLE


def waits_for(record: StepRecord, target: Target) -> bool:
    """Each wait state names the machine that the step waits for."""
    from scripts.direct import step_record
    from scripts.direct.step_selection import Pinned
    from scripts.build_targets.target_config import LocalTarget

    states = step_record.StepState
    if record.state is states.WAITING_HOLD:
        return isinstance(target, LocalTarget)
    if record.state is states.WAITING_MAC:
        return target.platform == "macos" and (target.name in record.eligible_targets
                                               or record.selection == Pinned(target.name))
    # verify.sh writes the selected target with each waiting_ssh state.
    return record.state is states.WAITING_SSH and record.selected_target == target.name


def waiting_steps(target: Target) -> int:
    """Count the steps that wait for the target. A target that runs a step has no waiting work."""
    from scripts.direct import step_record
    from scripts.build_targets.target_config import LocalTarget

    states = step_record.StepState
    local = (states.ON_NATEDEV, states.LOCAL_NONCOMPILING)
    records = step_record.live_records()
    for record in records:
        if (record.state in local and isinstance(target, LocalTarget)
                or record.state in (states.ON_SSH, states.ON_MAC) and record.selected_target == target.name):
            return 0
    return sum(waits_for(record, target) for record in records)


def fresh_alert(paths: WatchPaths, now: float) -> mac_idle_alert.SavedAlert | NoFreshAlert:
    saved = mac_idle_alert.read_alert(paths.mac.state / "alert.json")
    if not isinstance(saved, dict) or now - saved["written"] > mac_idle_alert.read_idle_config().stale_seconds:
        return NO_FRESH_ALERT
    return saved


def mac_reading(paths: WatchPaths, now: float) -> Reading:
    """Read the Mac idle watch result of this pass. It knows Mac claims, CI jobs and disk exclusions."""
    saved = fresh_alert(paths, now)
    if isinstance(saved, NoFreshAlert) or saved["state"] == "unreadable":
        return NO_CHANGE
    if saved["state"] == "unreachable":
        # The Mac reads unreachable only after a failed probe. While no step waits, its clear check ends the push.
        return Outage(UnreachableMacAlert(saved), saved["since"]) if saved["waiting"] else NO_CHANGE
    if saved["state"] == "idle" and saved["cause"] in ("free", "claim_idle", "disk") and saved["waiting"]:
        return Outage(StepsWait(saved["waiting"]), FIRST_SEEN)
    return NO_OUTAGE


def newest_good_start() -> float:
    """The time of the newest good AWS launch. 0 means none."""
    evidence = launch_evidence()
    if evidence["kind"] == "working":
        return evidence["last_good_at"]
    return evidence.get("last_good_at", 0.0) if evidence["kind"] == "refused" else 0.0


def waits_for_scaler(candidates: tuple[CandidateEligibility, ...], name: str) -> bool:
    """A step waits for the scaler when the scaler is a candidate and no fixed cause excludes it."""
    from scripts.build_queue.placement import FixedExclusion

    return any(candidate.destination.target == name and not isinstance(candidate.eligibility, FixedExclusion)
               for candidate in candidates)


def scaler_reading(target: ScalerTarget, now: float) -> Reading:
    """Read the published queue view, the same read as the Builds page (List 948).

    A step that runs on the scaler ends the outage. The outage starts at the later of the oldest wait and the newest
    good launch, so a launch refusal does not move it. A stale view proves nothing, so the saved state stays.
    """
    from scripts.build_queue import admission_protocol, queue_snapshot

    try:
        published = queue_snapshot.read_view_snapshot(store.root() / "admission")
    except admission_protocol.AdmissionUnavailable:
        return NO_CHANGE
    if published.fresh_until < now:
        return NO_CHANGE
    view = published.reading.view
    if any(step.assignment_target == target.name for step in view.running):
        return NO_OUTAGE
    starts = [step.since for step in view.waiting if waits_for_scaler(step.placement_candidates, target.name)]
    if not starts:
        return NO_OUTAGE
    return Outage(StepsWait(len(starts)), max(min(starts), newest_good_start()))


def read_machine(target: RegisteredTarget, transport: Transport, paths: WatchPaths, now: float) -> Reading:
    from scripts.build_targets.target_config import ScalerTarget, SshTarget, uses_legacy_mac_layout

    if isinstance(target, ScalerTarget):
        return scaler_reading(target, now)
    if isinstance(target, SshTarget) and uses_legacy_mac_layout(target.platform):
        return mac_reading(paths, now)
    broken = unusable(target, transport)
    if isinstance(broken, Outage):
        return broken
    count = waiting_steps(target)
    return Outage(StepsWait(count), FIRST_SEEN) if count else NO_OUTAGE


def cause_text(cause: Unusable | StepsWait) -> str:
    if isinstance(cause, Unusable):
        text = display_field(cause.reason)
        return text if text.endswith(".") else text + "."
    return f"{mac_idle_alert.waiting_steps_text(cause.count)} for it, and nobody turned it off."


def send_session(to: str, text: str, key: str, *, require_delivery: bool = False) -> bool:
    """Send one session message. A key that the sender already has gives no second delivery."""
    from scripts.message import send_budget, send_result
    from scripts.message.session_send import session_send_argv

    command = session_send_argv(to, sender=SENDER)
    command.extend(["--key", key])
    try:
        result = subprocess.run(command, input=text, text=True, capture_output=True,
                                timeout=send_budget.seconds(), check=False)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"Machine watch: message to {to} failed: {error}", file=sys.stderr)
        return False
    outcome = send_result.send_outcome(result.returncode, result.stdout)
    if isinstance(outcome, send_result.ConfirmedSendOutcome):
        header = outcome.header
        if header.outcome == "sent":
            return True
        if not require_delivery and header.outcome in ("skipped", "queued", "kept"):
            return True
        if header.outcome == "skipped" and (
                header.detail.startswith("postmaster confirmed delivery of entry ")
                or header.detail == "the transcript contains the relay receipt"):
            return True
    print(f"Machine watch: message to {to} not confirmed: {result.stdout.strip() or result.returncode}",
          file=sys.stderr)
    return False


def push_to_nate(machine: str, since: float, now: float) -> bool:
    """A machine that nate repairs is a plain SSH or local machine, so its only unusable cause is no connection."""
    from scripts.notify import push_texts

    rendered = push_texts.render(UNREACHABLE_TEXT, machine=machine, minutes=str(int((now - since) // 60)))
    start = str(int(since))
    return push_texts.send_user_push(
        rendered, sender=SENDER, key=f"machine-watch-{machine}-{start}",
        send_timeout_s=mac_idle_alert.read_idle_config().send_timeout_s,
        clears_when=f"{SCRIPTS}/lib/py {SCRIPTS}/buildlog/machine_watch.py cleared --machine {machine} --since {start}")


def notice_kind(transport: Transport,
                cause: Unusable | StepsWait | UnreachableMacAlert) -> NoticeKind:
    """A push goes only for an action that only nate can take. A machine that takes no work is ours to repair."""
    if isinstance(cause, UnreachableMacAlert) or isinstance(cause, Unusable) and nate_repairs(transport):
        return NoticeKind.PUSH
    return NoticeKind.MESSAGE


# The Machine down, Mac held but idle and AWS machine watch rows on the Alerts page (scripts/alerts/registry.py).
# The machine switch enabled.<machine> is the one switch per machine: a machine that is off sends nothing.
MACHINE_DOWN_ALERT = 1
HELD_IDLE_ALERT = 2
AWS_ALERT = 66
# The AWS cloud gate target in build_targets.conf. AWS_ALERT applies to it.
AWS_TARGET = "claude-aws"
AWS_SERVICE_ALERT = 69
ADMISSION_SERVICE_ALERT = 70
AWS_TICK_ALERT = 71
ADMISSION_PASS_ALERT = 72
AWS_UNIT = "aws-target.service"
ADMISSION_UNIT = "build-admission.service"


@dataclass(frozen=True)
class ServiceHealth:
    fault: str | None
    active_seconds: float = 0


def service_health(unit: str) -> ServiceHealth:
    """Read the service state and the time since it started."""
    try:
        result = subprocess.run(["systemctl", "--user", "show",
                                 "--property=ActiveState,LoadState,ActiveEnterTimestampMonotonic", "--", unit],
                                capture_output=True, text=True, timeout=2, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"Machine watch: cannot read {unit}: {error}", file=sys.stderr)
        return ServiceHealth(None)
    states = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    active = states.get("ActiveState")
    if states.get("LoadState") == "not-found":
        return ServiceHealth(f"{unit} is missing")
    if active in ("failed", "inactive"):
        return ServiceHealth(f"{unit} is {active}")
    if result.returncode or active not in ("active", "reloading"):
        return ServiceHealth(None)
    started = states.get("ActiveEnterTimestampMonotonic", "")
    started_us = int(started) if started.isascii() and started.isdecimal() else 0
    uptime = time.monotonic() - started_us / 1_000_000 if started_us else 0
    return ServiceHealth("", uptime)


def health_alert(paths: WatchPaths, number: int, fault: str | None, last_healthy: Callable[[], str]) -> None:
    """Keep one key per outage and confirm delivery to each recipient."""
    path = paths.state / "health" / f"alert-{number}.json"
    if fault == "" or not switch.allowed(number):
        path.unlink(missing_ok=True)
        return
    saved = mac_idle.read_record(path)
    key, text, delivered = saved.get("key"), saved.get("text"), saved.get("delivered")
    if isinstance(key, str) and isinstance(text, str) and isinstance(delivered, list):
        confirmed = cast(list[object], delivered)
    else:
        if fault is None:
            return
        key = f"machine-watch-{number}-{uuid4().hex}"
        text = f"Machine watch: {fault}.\nLast healthy commit: {last_healthy() or 'unavailable'}."
        confirmed = list[object]()
        mac_idle.write_record(path, {"key": key, "text": text, "delivered": confirmed})
    for to in SESSION_RECEIVERS:
        if to not in confirmed and send_session(to, text, key, require_delivery=True):
            confirmed.append(to)
            mac_idle.write_record(path, {"key": key, "text": text, "delivered": confirmed})


def evidence_time(record: dict[str, object], key: str) -> float | None:
    value = record.get(key)
    return float(cast(float, value)) if mac_idle_alert.nonnegative_time(value) else None


def admission_commit(written_at: float | None) -> str:
    """Find the admission revision that was ready before the last completed pass."""
    if written_at is None:
        return ""
    prefix = "memory admission: ready with git revision "
    try:
        result = subprocess.run(["journalctl", "--user", "-u", ADMISSION_UNIT, "--no-pager", "-o", "cat", "-n", "1",
                                 f"--until=@{written_at:.6f}", f"--grep=^{prefix}"],
                                capture_output=True, text=True, timeout=2, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    revision = result.stdout.strip().removeprefix(prefix)
    return revision if result.returncode == 0 and re.fullmatch(r"[a-f0-9]{40,64}", revision) else ""


def watch_admission_health(paths: WatchPaths, now: float) -> None:
    queue = mac_idle.read_record(store.root() / "admission" / "queue.json")
    written_at = evidence_time(queue, "written_at")
    seen_path = paths.state / "health" / "admission-pass-seen.json"
    seen = evidence_time(mac_idle.read_record(seen_path), "written_at")
    if written_at is not None and (seen is None or written_at > seen):
        mac_idle.write_record(seen_path, {"written_at": written_at})
        seen = written_at
    commit = lambda: admission_commit(seen)
    health_alert(paths, ADMISSION_SERVICE_ALERT, service_health(ADMISSION_UNIT).fault, commit)
    if written_at is None:
        health_alert(paths, ADMISSION_PASS_ALERT, "The admission pass record is missing or unreadable", commit)
        return
    config = conf.read("build_admission")
    interval = max(config.number("running_pass_seconds"), config.number("waiting_pass_seconds"),
                   config.number("min_pass_gap_seconds"))
    deadline = interval + config.number("query_timeout_seconds")
    fault = f"The last admission pass is older than {deadline:g} s" if now - written_at > deadline else ""
    health_alert(paths, ADMISSION_PASS_ALERT, fault, commit)


def watch_aws_health(paths: WatchPaths, now: float) -> None:
    from scripts.mac_test.mac_test import machine_switched_off

    if machine_switched_off(AWS_TARGET):
        for number in (AWS_SERVICE_ALERT, AWS_TICK_ALERT):
            health_alert(paths, number, "", lambda: "")
        return
    from scripts.aws_target.aws_target import read_tick_health
    from scripts.build_targets.target_config import ssh_target_state_directory

    tick = read_tick_health(ssh_target_state_directory("aws"))
    saved_commit = tick.get("last_healthy_commit")
    revision = saved_commit if isinstance(saved_commit, str) and re.fullmatch(r"[a-f0-9]{40,64}", saved_commit) else ""
    service = service_health(AWS_UNIT)
    health_alert(paths, AWS_SERVICE_ALERT, service.fault, lambda: revision)
    finished = evidence_time(tick, "finished_at")
    failure = tick.get("failure")
    if finished is not None and isinstance(failure, str) and failure:
        fault: str | None = f"AWS tick failed: {display_field(failure)}"
    else:
        config = conf.read("aws_target")
        deadline = config.whole("refresh_interval_s") + config.whole("refresh_timeout_s")
        if finished is None or not isinstance(failure, str):
            fault = f"No AWS tick record after {deadline} s" if service.active_seconds > deadline else None
        else:
            fault = f"The last AWS tick is older than {deadline} s" if now - finished > deadline else ""
    health_alert(paths, AWS_TICK_ALERT, fault, lambda: revision)


def send_notice(machine: str, kind: NoticeKind, cause: Unusable | StepsWait | UnreachableMacAlert,
                since: float, now: float) -> bool:
    if not switch.allowed(MACHINE_DOWN_ALERT) or machine == AWS_TARGET and not switch.allowed(AWS_ALERT):
        return True
    if isinstance(cause, UnreachableMacAlert):
        return mac_idle.push_outage(cause.alert, now)
    if kind is NoticeKind.PUSH:
        return push_to_nate(machine, since, now)
    text = (f"Machine watch: {machine} has run no work for {int((now - since) // 60)} min. {cause_text(cause)}\n"
            + f"Check {machine}. This message goes once for this outage.")
    # Send to each receiver, then confirm all. A retry sends again, and the key stops a second delivery.
    sent = [send_session(to, text, f"machine-watch-{machine}-{int(since)}") for to in SESSION_RECEIVERS]
    return all(sent)


def nate_ordered(block: PendingMacBlock | ActiveMacBlock, machine: str) -> bool:
    """A block that nate ordered names him in its reason, or the machine switch is off."""
    from scripts.mac_test import mac_test

    return (re.search(r"\bnate\b", block.reason, re.IGNORECASE) is not None
            or mac_test.machine_switched_off(machine))


def holder_showrunner(block: PendingMacBlock | ActiveMacBlock) -> Showrunner:
    """The block's showrunner, else the showrunner in the holder's unit labels."""
    from scripts.mac_test import mac_test

    if isinstance(block.showrunner, mac_test.NamedShowrunner):
        return block.showrunner
    if isinstance(block.delivery, mac_test.RecordedSession):
        label = mac_idle.unit_labels_for([block.delivery.name], os.environ).get(block.delivery.name)
        if label is not None and label.showrunner != "—":
            return mac_test.NamedShowrunner(label.showrunner)
    return mac_test.NO_SHOWRUNNER


def watch_idle_block(machine: str, paths: WatchPaths, now: float, notice: float) -> None:
    """A unit block that holds the Mac with no Mac work past the notice time sends one message to each receiver.

    The receivers are bob and the holder's showrunner. A block that nate ordered sends none.
    """
    from scripts.mac_test import mac_test

    if not switch.allowed(HELD_IDLE_ALERT):
        return
    path = paths.state / f"{machine}-block.json"
    saved = fresh_alert(paths, now)
    if isinstance(saved, NoFreshAlert) or (saved["state"], saved["cause"]) != ("idle", "blocked"):
        path.unlink(missing_ok=True)
        return
    try:
        block = mac_test.read_block(paths.mac.mac_state / "block.json")
    except mac_test.StateReadError:
        return
    if isinstance(block, mac_test.NoMacBlock) or nate_ordered(block, machine):
        path.unlink(missing_ok=True)
        return
    since = max(saved["since"], block.since.timestamp())
    if now - since < notice:
        return
    previous = read_block_notice(path)
    notice_row: SavedBlockNotice = {"since": since, "sent": []}
    if not isinstance(previous, NoSavedNotice) and int(previous["since"]) == int(since):
        notice_row["sent"] = previous["sent"]
    showrunner = holder_showrunner(block)
    recipients = ("bob", showrunner.name) if isinstance(showrunner, mac_test.NamedShowrunner) else ("bob",)
    holder = display_field(block.holder)
    text = (f"Machine watch: {holder} has blocked the Mac for {int((now - since) // 60)} min, and the Mac ran no "
            + f"work in that time. Block reason: {display_field(block.reason)}.\n"
            + f"Ask {holder} to use the Mac or to remove the block with /build:mac unblock.")
    for recipient in recipients:
        if recipient in notice_row["sent"]:
            continue
        if send_session(recipient, text, f"machine-watch-{machine}-block-{int(since)}"):
            notice_row["sent"].append(recipient)
            mac_idle.write_record(path, notice_row)


def watch_machine(target: RegisteredTarget, paths: WatchPaths, now: float, settings: conf.ConfigRead) -> None:
    """Apply the one rule to one machine."""
    from scripts.build_targets.target_config import SshTarget, uses_legacy_mac_layout
    from scripts.mac_test import mac_test
    from scripts.mac_test.eligibility import MAC_LINUX_TARGET

    notice = notice_seconds(target.name, settings)
    if isinstance(target, SshTarget) and uses_legacy_mac_layout(target.platform):
        try:
            watch_idle_block(target.name, paths, now, notice)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            # A failed block check must not stop the outage notice below.
            print(f"Machine watch: {target.name} block check failed: {error}", file=sys.stderr)
    path = paths.state / f"{target.name}.json"
    if mac_test.machine_switched_off(target.name):
        # A switched-off machine ends a sent notice, so a new outage sends again when the switch is on.
        # A block or a hold does not stop the notice: an outage with the switch on is an error (List 2531).
        path.unlink(missing_ok=True)
        return
    saved = read_notice(path)
    awaiting_guest_answer = False
    if target.name == MAC_LINUX_TARGET and not isinstance(saved, NoSavedNotice) and saved["kind"] is NoticeKind.PUSH:
        answer = _guest_answer_after(saved["since"])
        if isinstance(answer, _NoFreshGuestAnswer) and saved["sent"]:
            _probe_idle_guest(settings, now)
            answer = _guest_answer_after(saved["since"])
        if isinstance(answer, _FreshGuestAnswer):
            saved = NO_SAVED_NOTICE
            now = max(now, answer.at)
        else:
            awaiting_guest_answer = True
    transport = transport_for(target)
    reading = read_machine(target, transport, paths, now)
    if awaiting_guest_answer and (not isinstance(reading, Outage) or not isinstance(reading.cause, Unusable)):
        reading = Outage(Unusable("Builds could not connect to it (no fresh answer)"), FIRST_SEEN)
    if isinstance(reading, NoChange):
        return
    if isinstance(reading, NoOutage):
        path.unlink(missing_ok=True)
        return
    # One outage sends one notice. Only the end of the outage, a change of notice kind, or a machine that is off on
    # purpose clears "sent". A lost or unreadable state file can send one more notice for the same outage.
    kind = notice_kind(transport, reading.cause)
    kept = saved if not isinstance(saved, NoSavedNotice) and saved["kind"] is kind else NO_SAVED_NOTICE
    if isinstance(reading.since, FirstSeen):
        since = now if isinstance(kept, NoSavedNotice) else kept["since"]
    else:
        since = reading.since
    sent = not isinstance(kept, NoSavedNotice) and int(kept["since"]) == int(since) and kept["sent"]
    if not sent and now - since >= notice:
        sent = send_notice(target.name, kind, reading.cause, since, now)
    mac_idle.write_record(path, SavedNotice(since=since, sent=sent, kind=kind))


def watch_once(paths: WatchPaths, now: float) -> None:
    """Run the Mac idle watch, then the one rule for each machine."""
    try:
        mac_idle.watch_once(paths.mac, now)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Machine watch: Mac idle check failed: {error}", file=sys.stderr)
    paths.state.mkdir(parents=True, exist_ok=True)
    with (paths.state / "watch.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        for check in (watch_admission_health, watch_aws_health):
            try:
                check(paths, now)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(f"Machine watch: {check.__name__} failed: {error}", file=sys.stderr)
        settings = conf.read("build_targets")
        for target in machines():
            try:
                watch_machine(target, paths, now, settings)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(f"Machine watch: {target.name} check failed: {error}", file=sys.stderr)


def cleared(machine: str, since: float) -> bool:
    """The clear check of a phone push: the machine switch is off, or the saved push outage ended."""
    from scripts.mac_test import mac_test
    from scripts.mac_test.eligibility import MAC_LINUX_TARGET

    if mac_test.machine_switched_off(machine):
        return True
    path = watch_paths().state / f"{machine}.json"
    if not path.exists():
        return True
    saved = read_notice(path)
    if isinstance(saved, NoSavedNotice):
        return False
    if saved["kind"] is not NoticeKind.PUSH or int(saved["since"]) != int(since):
        return True
    return machine == MAC_LINUX_TARGET and isinstance(_guest_answer_after(saved["since"]), _FreshGuestAnswer)


def main(args: list[str]) -> int:
    if len(args) == 5 and args[0] == "cleared" and args[1] == "--machine" and args[3] == "--since":
        try:
            since = float(args[4])
        except ValueError:
            return 2
        if not math.isfinite(since):
            return 2
        return int(not cleared(args[2], since))
    if args == ["watch"]:
        watch_once(watch_paths(), time.time())
        return 0
    print("usage: machine_watch.py cleared --machine NAME --since SECONDS | watch", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
