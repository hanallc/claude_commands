"""One watch for every build machine: one notice when a machine runs no work for too long.

A machine with enabled.<machine> on sends a notice when it runs no work past the notice time.
Nate gets a phone push when a machine fails in a way that requires his action.
Other outage notices go to the machine-outage-alerts duty holder.
`buildlog sample` runs `watch_once` each minute on natedev.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import fcntl
import json
import math
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, NotRequired, TypedDict, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from scripts.alerts import switch
from scripts.buildlog import mac_idle, mac_idle_alert, store
from scripts.lib import conf
from scripts.lib.display_text import display_field

if TYPE_CHECKING:
    from scripts.aws_target.launch_evidence import LaunchesRefused, LaunchesWorking, NoLaunchEvidence
    from scripts.build_targets.execution_transport import ExecutionTransport
    from scripts.build_targets.target_config import RegisteredTarget, ScalerTarget, Target
    from scripts.direct.step_record import StepRecord
    from scripts.mac_test.claim_state import ActiveMacBlock, PendingMacBlock, Showrunner

SCRIPTS = Path(__file__).resolve().parents[1]
SENDER = "Machine watch"
UNREACHABLE_TEXT = "machine_watch.unreachable"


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
class AwsStepsWait:
    """These AWS reasons keep steps in the queue."""

    count: int
    reasons: tuple[str, ...]
    needs_person: bool
    waiting_since: float
    daily_limit_day: str = ""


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
    cause: Unusable | StepsWait | AwsStepsWait | UnreachableMacAlert
    since: float | FirstSeen


@dataclass(frozen=True)
class NoOutage:
    """The machine runs work, or nothing waits for it."""


NO_OUTAGE = NoOutage()


@dataclass(frozen=True)
class NoChange:
    """The reading cannot end or start an outage, so the saved state stays."""


NO_CHANGE = NoChange()


@dataclass(frozen=True)
class MacReadingLost:
    """The watch cannot count idle time until it gets a good Mac reading."""


MAC_READING_LOST = MacReadingLost()


@dataclass(frozen=True)
class DailyLimitReading:
    """The daily limit and any other outage need separate notices."""

    limit: AwsStepsWait
    other: Outage | NoOutage


Reading = Outage | NoOutage | NoChange | MacReadingLost | DailyLimitReading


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
    """The cloud gate starts a new box for each run, so no transport reaches it. The producer repairs it."""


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
    waiting_since: NotRequired[float]


class SavedBlockNotice(TypedDict):
    since: float
    sent: list[str]


@dataclass(frozen=True)
class NoSavedNotice:
    """The file is missing or unreadable. One more notice can then go for the same outage."""


NO_SAVED_NOTICE = NoSavedNotice()


def read_notice(path: Path, *, include_waiting_since: bool = False) -> SavedNotice | NoSavedNotice:
    """Read the notice. The watch can also read the timestamp that identifies the AWS wait."""
    row = mac_idle.read_record(path)
    since, sent, kind = row.get("since"), row.get("sent"), row.get("kind")
    if not mac_idle_alert.nonnegative_time(since) or type(sent) is not bool or kind not in list(NoticeKind):
        return NO_SAVED_NOTICE
    notice = SavedNotice(since=float(cast(float, since)), sent=sent, kind=NoticeKind(cast(str, kind)))
    waiting_since = row.get("waiting_since")
    if include_waiting_since and mac_idle_alert.nonnegative_time(waiting_since):
        notice["waiting_since"] = float(cast(float, waiting_since))
    return notice


def read_block_notice(path: Path) -> SavedBlockNotice | NoSavedNotice:
    row = mac_idle.read_record(path)
    since, sent = row.get("since"), row.get("sent")
    if (not mac_idle_alert.nonnegative_time(since) or not isinstance(sent, list)
            or not all(isinstance(name, str) for name in cast(list[object], sent))):
        return NO_SAVED_NOTICE
    return {"since": float(cast(float, since)), "sent": cast(list[str], sent)}


def switched_off(machine: str) -> bool:
    """The machine switch is off. The Linux guest runs on the Mac, so a Mac switched off turns it off too."""
    from scripts.mac_test import mac_test
    from scripts.mac_test.eligibility import MAC_LINUX_CLAIM_TARGET, MAC_LINUX_TARGET

    machines = (machine, MAC_LINUX_CLAIM_TARGET) if machine == MAC_LINUX_TARGET else (machine,)
    return any(mac_test.machine_switched_off(name) for name in machines)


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
    """Nate repairs a local or plain SSH machine that does not answer. The producer repairs a Hana or cloud gate machine."""
    from scripts.build_targets.execution_transport import HanaGpuNextestTransport

    return not isinstance(transport, HanaGpuNextestTransport | ScalerMachine)


# A journal changed less than this long before the read is read again: an append in the same clock tick keeps its mtime.
_SETTLED_NS = 2_000_000_000


def _journal_stamp(path: Path) -> list[int] | None:
    try:
        status = path.stat()
    except OSError:
        return None
    return [status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns]


def _saved_evidence(path: Path, stamp: list[int]) -> NoLaunchEvidence | LaunchesWorking | LaunchesRefused | None:
    """The evidence saved for this journal stamp, or None."""
    from scripts.aws_target.launch_evidence import LAUNCH_REFUSAL_REASONS, OtherLaunchRefusal

    try:
        saved = cast(object, json.loads(path.read_text()))
    except (OSError, ValueError):
        return None
    if not isinstance(saved, dict):
        return None
    fields = cast(dict[str, object], saved)
    evidence = fields.get("evidence")
    if fields.get("journal") != stamp or not isinstance(evidence, dict):
        return None
    row = cast(dict[str, object], evidence)

    def moment(key: str) -> float | None:
        value = row.get(key)
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    kind, latest, last_good = row.get("kind"), moment("latest_attempt_at"), moment("last_good_at")
    if kind == "no-evidence":
        return {"kind": "no-evidence"}
    if kind == "working" and latest is not None and last_good is not None:
        return {"kind": "working", "last_good_at": last_good, "latest_attempt_at": latest}
    code, first, count = row.get("code"), moment("first_at"), row.get("count")
    if (kind != "refused" or latest is None or first is None or type(count) is not int
            or code not in tuple(OtherLaunchRefusal)):
        return None
    refusal = OtherLaunchRefusal(cast(str, code))
    refused: LaunchesRefused = {"kind": "refused", "code": refusal, "latest_attempt_at": latest,
                                "reason": LAUNCH_REFUSAL_REASONS.get(refusal, "The launch could not proceed."),
                                "first_at": first, "count": count}
    if last_good is not None:
        refused["last_good_at"] = last_good
    return refused


def launch_evidence() -> NoLaunchEvidence | LaunchesWorking | LaunchesRefused:
    """Read the AWS launch evidence as the AWS page does, from the launch journal index.

    Only the rows from the newest good launch on decide the evidence. A fallback row counts only when no row anywhere
    requested its attempt, and a request row can come before that launch, so the index names the requested attempts.
    A read of every row took 256 MB and 2 s each minute on natedev (List 2734, Dec 13).
    The reader checks only the index rows from the newest launch on, so a pass reads about 1 MB.
    A pass saves its evidence with the journal stamp. When the journal has not changed, the next pass reads no journal
    or index byte (List 2734).
    """
    from scripts.aws_target import launch_evidence as evidence, launch_watch, ledger
    from scripts.lib.atomic_file import write_text_atomic
    from scripts.build_targets.target_config import ssh_target_state_directory

    directory = ssh_target_state_directory("aws")
    journal = directory / launch_watch.JOURNAL
    saved_path = state_dir() / "launch_evidence.json"
    stamp = _journal_stamp(journal)
    if stamp is not None and (saved := _saved_evidence(saved_path, stamp)) is not None:
        return saved
    history = ledger.GateSpendingReader(directory).read_recent_launch_history()
    newest = history.newest_launch_at()
    rows = [row for _, row in history.window(-math.inf if newest is None else newest, math.inf)]
    fallbacks = {attempt for row in rows if row.get("result") == "fallback" and isinstance(attempt := row.get("attempt"), str)}
    found = evidence.launch_evidence(rows, history.attempts_with_results(fallbacks, evidence.LAUNCH_REQUEST_RESULTS))
    if stamp is not None and _journal_stamp(journal) == stamp and time.time_ns() - stamp[3] >= _SETTLED_NS:
        try:
            saved_path.parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(saved_path, json.dumps({"journal": stamp, "evidence": found}, separators=(",", ":")))
        except OSError as error:
            print(f"Machine watch: AWS launch evidence not saved: {error}", file=sys.stderr)
    return found


def refused_credential() -> Outage | Usable:
    """Use the launch evidence of the AWS page. A credential refusal makes the GPU route unusable.

    The run of refusals starts at its oldest refusal after the newest good launch, so a run that is older than the
    notice time sends its notice at once. Only a credential code or BLOCKED counts as the newest refusal: another
    code, such as a service error, can end by itself. A fallback row counts only when no row anywhere requested its
    attempt, as on the page.
    """
    from scripts.aws_target.launch_evidence import LAUNCH_REFUSAL_REASONS

    evidence = launch_evidence()
    if evidence["kind"] != "refused" or evidence["code"] not in LAUNCH_REFUSAL_REASONS:
        return USABLE
    return Outage(Unusable(evidence["reason"]), evidence["first_at"])


def _guest_failure_pending() -> bool:
    """Keep a guest outage open until a probe answers."""
    from scripts.mac_test import eligibility

    backoff = eligibility.backoff_path(eligibility.MAC_LINUX_TARGET)
    for path in (backoff, eligibility.failed_probe_path(backoff.parent)):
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
    """Only a fixed cause counts: a refused setup, a refused key, or an unreachable SSH target."""
    from scripts.aws_target import hana_placement
    from scripts.build_targets import targets
    from scripts.build_targets.execution_transport import HanaGpuNextestTransport
    from scripts.build_targets.target_config import SshTarget
    from scripts.mac_test.eligibility import MAC_LINUX_TARGET

    if not isinstance(target, SshTarget):
        return USABLE
    if isinstance(transport, HanaGpuNextestTransport):
        setup = hana_placement.open_setup(transport)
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
    from scripts.build_queue import mac_install_hold

    saved = fresh_alert(paths, now)
    if isinstance(saved, NoFreshAlert):
        return NO_CHANGE
    if saved["state"] == "unreadable":
        return MAC_READING_LOST
    if saved["state"] == "unreachable":
        # The Mac reads unreachable only after a failed probe. While no step waits, its clear check ends the push.
        return Outage(UnreachableMacAlert(saved), saved["since"]) if saved["waiting"] else MAC_READING_LOST
    if mac_install_hold.alerted_install_holds_mac(paths.mac.admission):
        return NO_OUTAGE
    if "continuing_outage" in saved:
        return NO_CHANGE
    if saved["state"] == "idle" and saved["cause"] in ("free", "claim_idle", "disk"):
        if saved["waiting"]:
            return Outage(StepsWait(saved["waiting"]), FIRST_SEEN)
        # A younger step waits, so the outage continues.
        if saved.get("all_waiting"):
            return NO_CHANGE
    return NO_OUTAGE


def newest_good_start() -> float:
    """The time of the newest good AWS launch. 0 means none."""
    evidence = launch_evidence()
    if evidence["kind"] == "working":
        return evidence["last_good_at"]
    return evidence.get("last_good_at", 0.0) if evidence["kind"] == "refused" else 0.0


ALL_GATE_TARGETS_OFF = "All gate targets are off"


def blocked_gate_scalers(registry: conf.ConfigRead) -> tuple[str, ...]:
    """Return the gate scalers in registry order when all gate lanes are closed."""
    from scripts.build_targets import target_config
    from scripts.build_targets.gate_targets import gate_reason_label

    try:
        targets = target_config.read_registered_targets(purpose=target_config.RegistryRead.STRICT_PLACEMENT,
                                                        configuration=registry)
        gates = tuple(target for target in targets if gate_reason_label(registry, target) is not None)
        if all(isinstance(target_config.enabled_lane_limit(registry, target.name, "claude_commands", required=True),
                          target_config.ClosedLane) for target in gates):
            return tuple(target.name for target in gates if isinstance(target, target_config.ScalerTarget))
    except conf.Unusable:
        pass
    return ()


def daily_limit_day(now: float) -> str:
    """Use the same day boundary as the AWS spending limit."""
    zone = conf.read_or_repository("aws_target").text("accounting_zone")
    try:
        return datetime.fromtimestamp(now, ZoneInfo(zone)).date().isoformat()
    except ZoneInfoNotFoundError as error:
        raise ValueError(f"Unknown AWS accounting zone {zone}") from error


@dataclass
class AwsWaitGroup:
    """Steps that share one notice and one start time."""

    starts: list[float] = field(default_factory=list)
    immediate_starts: list[float] = field(default_factory=list)
    reasons: dict[str, None] = field(default_factory=dict)

    def add(self, since: float, words: str, immediate: bool) -> None:
        self.starts.append(since)
        if immediate:
            self.immediate_starts.append(since)
        if words:
            self.reasons[words] = None

    def cause(self, day: str = "") -> AwsStepsWait:
        return AwsStepsWait(len(self.starts), tuple(self.reasons), bool(self.immediate_starts),
                            min(self.immediate_starts or self.starts), day)


def scaler_reading(target: ScalerTarget, now: float, *, blocked_scalers: tuple[str, ...] = (),
                   notified_day: str = "") -> Reading:
    """Read the published queue view, the same read as the Builds page (List 948).

    A running step clears waits that can recover without a person. A stale view keeps the saved state.
    """
    from scripts.build_queue import admission_protocol, placement, queue_snapshot

    try:
        published = queue_snapshot.read_view_snapshot(store.root() / "admission")
    except admission_protocol.AdmissionUnavailable:
        return NO_CHANGE
    if published.fresh_until < now:
        return NO_CHANGE
    view = published.reading.view
    if blocked_scalers:
        blocked = [step.since for step in view.waiting
                   if (step.gate_targets is not None and step.gate_targets.names)
                   or any(candidate.destination.target in blocked_scalers
                          and not isinstance(candidate.eligibility, placement.FixedExclusion)
                          for candidate in step.placement_candidates)]
        if not blocked:
            return NO_OUTAGE
        since = min(blocked)
        return Outage(AwsStepsWait(len(blocked), (ALL_GATE_TARGETS_OFF,), True, since), since)

    running = any(step.assignment_target == target.name for step in view.running)
    limits = AwsWaitGroup()
    others = AwsWaitGroup()
    for step in view.waiting:
        candidates = step.placement_candidates
        backup_ready = any(candidate.destination.target != target.name
                           and isinstance(candidate.eligibility, placement.AllowedHost) for candidate in candidates)
        for candidate in candidates:
            if candidate.destination.target != target.name:
                continue
            state = candidate.eligibility
            if isinstance(state, placement.FixedExclusion):
                continue
            reason = state.reason if not isinstance(state, placement.AllowedHost) else ""
            off = reason in ("off", placement.PLACEMENT_REASON_TEXT["off"],
                             placement.LANE_CLOSED) or placement.CLOUD_GATE_OFF_REASON in reason
            words = placement.candidate_reason_words(reason)
            folded = words.casefold()
            daily = "daily limit" in folded or "daily spending limit" in folded
            immediate = not backup_ready and (off or daily or "retry limit" in folded)
            if off and backup_ready or running and not immediate:
                continue
            group = limits if daily else others
            group.add(step.since, words, immediate)
            break
    other: Outage | NoOutage = NO_OUTAGE
    if others.starts:
        cause = others.cause()
        since = cause.waiting_since if cause.needs_person else max(cause.waiting_since, newest_good_start())
        other = Outage(cause, since)
    if limits.starts:
        day = daily_limit_day(now)
        if day != notified_day:
            return DailyLimitReading(limits.cause(day), other)
    return other


def read_machine(target: RegisteredTarget, transport: Transport, paths: WatchPaths, now: float) -> Reading:
    from scripts.build_targets.target_config import MAC_TARGET, ScalerTarget

    if isinstance(target, ScalerTarget):
        saved = mac_idle.read_record(paths.state / f"{target.name}-daily-limit.json")
        day = saved.get("day")
        return scaler_reading(target, now, notified_day=day if isinstance(day, str) else "")
    if target.name == MAC_TARGET:
        return mac_reading(paths, now)
    broken = unusable(target, transport)
    if isinstance(broken, Outage):
        # Another Mac can leave and return at any time, so its absence is no outage (List 2782).
        return NO_OUTAGE if target.platform == "macos" else broken
    count = waiting_steps(target)
    return Outage(StepsWait(count), FIRST_SEEN) if count else NO_OUTAGE


def cause_text(cause: Unusable | StepsWait | AwsStepsWait) -> str:
    if isinstance(cause, Unusable):
        text = display_field(cause.reason)
        return text if text.endswith(".") else text + "."
    waiting = mac_idle_alert.waiting_steps_text(cause.count)
    if isinstance(cause, AwsStepsWait):
        if cause.reasons == (ALL_GATE_TARGETS_OFF,):
            return f"{waiting}. {ALL_GATE_TARGETS_OFF}."
        reasons = " / ".join(display_field(reason).rstrip(".") for reason in cause.reasons)
        return f"{waiting} for it. AWS reports {reasons}." if reasons else f"{waiting} for it."
    return f"{waiting} for it, and nobody turned it off."


def send_session(to: str, text: str, key: str, *, once_per_key: bool = False) -> bool:
    """Ask the sender to protect a unique key across loss of local notice state."""
    from scripts.message import send_budget, send_result
    from scripts.message.session_send import session_send_argv

    options = () if once_per_key else ("--key", key)
    command = session_send_argv(to, *options, sender=SENDER, urgent=False, once_key=key if once_per_key else "")
    try:
        result = subprocess.run(command, input=text, text=True, capture_output=True,
                                timeout=send_budget.seconds(), check=False)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"Machine watch: message to {to} failed: {error}", file=sys.stderr)
        return False
    outcome = send_result.send_outcome(result.returncode, result.stdout)
    if isinstance(outcome, send_result.ConfirmedSendOutcome):
        if outcome.header.outcome in ("sent", "queued", "kept"):
            return True
        if outcome.header.outcome == "skipped":
            if not once_per_key:
                return True
            from scripts.message.send import is_once_accepted_skip

            return is_once_accepted_skip(outcome.header.detail)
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
                cause: Unusable | StepsWait | AwsStepsWait | UnreachableMacAlert) -> NoticeKind:
    """A push goes only for an action that only nate can take. A machine that takes no work is ours to repair."""
    if isinstance(cause, UnreachableMacAlert) or isinstance(cause, Unusable) and nate_repairs(transport):
        return NoticeKind.PUSH
    return NoticeKind.MESSAGE


# The Machine down, Mac held but idle and AWS machine watch rows on the Alerts page (scripts/alerts/registry.py).
# The machine switch suppresses its notice unless every Claude gate target is off.
MACHINE_DOWN_ALERT = 1
HELD_IDLE_ALERT = 2
AWS_ALERT = 66


def send_notice(target: RegisteredTarget, kind: NoticeKind, cause: Unusable | StepsWait | AwsStepsWait | UnreachableMacAlert,
                since: float, now: float) -> bool:
    from scripts.build_targets.target_config import ScalerTarget
    from scripts.production import duty_alert, staff

    if not switch.allowed(MACHINE_DOWN_ALERT) or isinstance(target, ScalerTarget) and not switch.allowed(AWS_ALERT):
        # A disabled alert cannot consume the first daily notice after the switch returns.
        return not (isinstance(cause, AwsStepsWait) and cause.daily_limit_day)
    machine = target.name
    if isinstance(cause, UnreachableMacAlert):
        return mac_idle.push_outage(cause.alert, now)
    if kind is NoticeKind.PUSH:
        return push_to_nate(machine, since, now)
    status = "has blocked steps" if isinstance(cause, AwsStepsWait) and cause.needs_person else "has run no work"
    text = (f"Machine watch: {machine} {status} for {int((now - since) // 60)} min. {cause_text(cause)}\n"
            + f"Check {machine}. This message goes once for this outage.")
    try:
        recipient = duty_alert.recipient(staff.Duty.MACHINE_OUTAGE_ALERTS)
    except (OSError, ValueError) as error:
        print(f"Machine watch: cannot route the outage alert: {error}", file=sys.stderr)
        return False
    if isinstance(cause, AwsStepsWait) and cause.daily_limit_day:
        key = f"machine-watch-{machine}-daily-limit-{cause.daily_limit_day}"
        return send_session(recipient.address, recipient.message(text), key, once_per_key=True)
    return send_session(recipient.address, recipient.message(text), f"machine-watch-{machine}-{int(since)}")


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
    """Report an idle Mac block after the notice time.

    Send to the build queue duty holder and the block holder's showrunner.
    A block that Nate ordered sends no alert.
    """
    from scripts.mac_test import mac_test
    from scripts.production import duty_alert, staff

    if not switch.allowed(HELD_IDLE_ALERT):
        return
    path = paths.state / f"{machine}-block.json"
    saved = fresh_alert(paths, now)
    if isinstance(saved, NoFreshAlert) or (
            "continuing_outage" not in saved and (saved["state"], saved["cause"]) != ("idle", "blocked")):
        path.unlink(missing_ok=True)
        return
    restart_wait = "continuing_outage" in saved and saved["state"] in ("busy", "unreachable", "unreadable")
    try:
        block = mac_test.read_block(paths.mac.mac_state / "block.json")
    except mac_test.StateReadError:
        if restart_wait:
            previous = read_block_notice(path)
            # Without the block start, the watch cannot tell which block a receiver heard about.
            if isinstance(previous, NoSavedNotice) or not previous["sent"]:
                mac_idle.write_record(path, SavedBlockNotice(since=now, sent=[]))
        return
    if isinstance(block, mac_test.NoMacBlock) or nate_ordered(block, machine):
        path.unlink(missing_ok=True)
        return
    previous = read_block_notice(path)
    notice_row: SavedBlockNotice = {"since": max(saved["since"], block.since.timestamp()), "sent": []}
    if "continuing_outage" in saved:
        if restart_wait:
            # A GitHub job or a lost reading restarts the wait for each remaining receiver.
            notice_row["since"] = now
            if not isinstance(previous, NoSavedNotice) and previous["since"] >= block.since.timestamp():
                notice_row["sent"] = previous["sent"]
            mac_idle.write_record(path, notice_row)
        return
    if not isinstance(previous, NoSavedNotice) and int(notice_row["since"]) <= previous["since"] <= now:
        notice_row = previous
    since = notice_row["since"]
    # A failed install that holds the Mac has its own alert. The wait starts again when that hold ends.
    if now - max(since, mac_idle_alert.message_wait_start(saved)) < notice:
        return
    showrunner = holder_showrunner(block)
    holder = display_field(block.holder)
    text = (f"Machine watch: {holder} has blocked the Mac for {int((now - since) // 60)} min, and the Mac ran no "
            + f"work in that time. Block reason: {display_field(block.reason)}.\n"
            + f"Ask {holder} to use the Mac or to remove the block with /build:mac unblock.")
    key = f"machine-watch-{machine}-block-{int(since)}"
    duty = staff.Duty.BUILD_QUEUE_ALERTS
    if duty not in notice_row["sent"]:
        try:
            recipient = duty_alert.recipient(duty)
            if send_session(recipient.address, recipient.message(text), key):
                notice_row["sent"].append(duty.value)
                mac_idle.write_record(path, notice_row)
        except (OSError, ValueError) as error:
            print(f"Machine watch: cannot send the idle block alert to {duty}: {error}", file=sys.stderr)
    if isinstance(showrunner, mac_test.NamedShowrunner) and showrunner.name not in notice_row["sent"]:
        if send_session(showrunner.name, text, key):
            notice_row["sent"].append(showrunner.name)
            mac_idle.write_record(path, notice_row)


def watch_machine(target: RegisteredTarget, paths: WatchPaths, now: float, settings: conf.ConfigRead) -> None:
    """Apply the notice rule to one machine."""
    from scripts.build_targets.target_config import MAC_TARGET, ScalerTarget
    from scripts.mac_test.eligibility import MAC_LINUX_TARGET

    notice = notice_seconds(target.name, settings)
    # The idle file and the block file hold the facts of MAC_TARGET only.
    if target.name == MAC_TARGET:
        try:
            watch_idle_block(target.name, paths, now, notice)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            # A failed block check must not stop the outage notice below.
            print(f"Machine watch: {target.name} block check failed: {error}", file=sys.stderr)
    path = paths.state / f"{target.name}.json"
    blocked_scalers = blocked_gate_scalers(settings) if isinstance(target, ScalerTarget) else ()
    # Only the first scaler reports a block that affects the complete gate queue.
    reports_block = bool(blocked_scalers and target.name == blocked_scalers[0])
    if not reports_block and (switched_off(target.name) or target.name in blocked_scalers):
        path.unlink(missing_ok=True)
        return
    saved = read_notice(path, include_waiting_since=True)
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
    reading = (scaler_reading(target, now, blocked_scalers=blocked_scalers)
               if reports_block and isinstance(target, ScalerTarget) else read_machine(target, transport, paths, now))
    if isinstance(reading, DailyLimitReading):
        limit = reading.limit
        since = limit.waiting_since if limit.needs_person else max(limit.waiting_since, newest_good_start())
        if limit.needs_person or now - since >= notice:
            if send_notice(target, NoticeKind.MESSAGE, limit, since, now):
                mac_idle.write_record(paths.state / f"{target.name}-daily-limit.json", {"day": limit.daily_limit_day})
        reading = reading.other
    if awaiting_guest_answer and (not isinstance(reading, Outage) or not isinstance(reading.cause, Unusable)):
        reading = Outage(Unusable("Builds could not connect to it (no fresh answer)"), FIRST_SEEN)
    if isinstance(reading, MacReadingLost):
        if not isinstance(saved, NoSavedNotice) and saved["kind"] is NoticeKind.MESSAGE and not saved["sent"]:
            path.unlink(missing_ok=True)
        return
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
    send_now = isinstance(reading.cause, AwsStepsWait) and reading.cause.needs_person
    if isinstance(reading.cause, AwsStepsWait) and send_now and not isinstance(kept, NoSavedNotice):
        waiting_since = kept.get("waiting_since")
        same_wait = (reading.cause.waiting_since == waiting_since if waiting_since is not None
                     else kept["since"] in (since, max(since, newest_good_start())))
        if same_wait:
            since = kept["since"]
    sent = not isinstance(kept, NoSavedNotice) and int(kept["since"]) == int(since) and kept["sent"]
    if not sent and (send_now or now - since >= notice):
        sent = send_notice(target, kind, reading.cause, since, now)
    saved_notice = SavedNotice(since=since, sent=sent, kind=kind)
    if isinstance(reading.cause, AwsStepsWait):
        saved_notice["waiting_since"] = reading.cause.waiting_since
    mac_idle.write_record(path, saved_notice)


def watch_once(paths: WatchPaths, now: float) -> None:
    """Check AWS launch refusals, Mac idle state, build machines and overdue AWS cost reads."""
    from scripts.aws_target import launch_watch
    from scripts.aws_target.ledger import CostLedger
    from scripts.build_targets.target_config import ssh_target_state_directory

    try:
        launch_watch.start(launch_watch.state_directory())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Machine watch: AWS launch watch failed: {error}", file=sys.stderr)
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
        settings = conf.read("build_targets")
        for target in machines():
            try:
                watch_machine(target, paths, now, settings)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(f"Machine watch: {target.name} check failed: {error}", file=sys.stderr)
    try:
        _ = CostLedger(ssh_target_state_directory('aws')).check_cost_read_overdue(conf.path('aws_target'), int(now))
    except (OSError, ValueError, ArithmeticError, subprocess.SubprocessError) as error:
        print(f"Machine watch: AWS cost read check failed: {error}", file=sys.stderr)


def cleared(machine: str, since: float) -> bool:
    """The clear check of a phone push: the switch of the machine or its Mac is off, or the saved push outage ended."""
    from scripts.mac_test.eligibility import MAC_LINUX_TARGET

    if switched_off(machine):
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
