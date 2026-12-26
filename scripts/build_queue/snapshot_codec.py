"""Encode and validate tagged domain records."""
from __future__ import annotations

from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import MISSING, fields, is_dataclass
from enum import Enum, auto
from functools import lru_cache
from operator import attrgetter
import math
import re
from pathlib import Path
from string import Formatter
from types import UnionType
from typing import TYPE_CHECKING, Callable, Literal, NewType, NotRequired, TypeGuard, cast, get_args, get_origin, get_type_hints, is_typeddict, override

from scripts.production import hold_words

if TYPE_CHECKING:
    from scripts.message.unit_labels import UnitLabels
    from scripts.production.staff import StaffId, StaffSnapshot

# Literal unions use typing.Union on Python 3.13.
LITERAL_UNION_ORIGIN = get_origin(Literal[0] | Literal[1])
UNKNOWN_CALLER = "unregistered session"
RAW_ID = re.compile(r"(?<![0-9a-f])(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{32})(?![0-9a-f])",
                    re.IGNORECASE)


class SnapshotReadPolicy(Enum):
    ALL_FIELDS = auto()
    ACQUISITION_FIELDS = auto()


_READ_POLICY = ContextVar("snapshot_read_policy", default=SnapshotReadPolicy.ALL_FIELDS)
_READ_STAFF: ContextVar[StaffSnapshot | None] = ContextVar("snapshot_staff", default=None)


@contextmanager
def snapshot_staff(members: StaffSnapshot) -> Generator[None]:
    """Supply staff for older holds during this read."""
    token = _READ_STAFF.set(members)
    try:
        yield
    finally:
        _READ_STAFF.reset(token)


@contextmanager
def snapshot_read_policy(policy: SnapshotReadPolicy) -> Generator[None]:
    """Limit omitted fields to the current reader and restore the previous policy."""
    token = _READ_POLICY.set(policy)
    try:
        yield
    finally:
        _READ_POLICY.reset(token)


@lru_cache(maxsize=None)
def acquisition_unused_fields(schema: type) -> frozenset[str]:
    """Each omitted field must have a default for the acquisition reader."""
    return frozenset(member.name for member in fields(schema)
                     if member.metadata.get("acquisition_unused") is True
                     and (member.default is not MISSING or member.default_factory is not MISSING))


@lru_cache(maxsize=None)
def snapshot_fields(schema: type) -> dict[str, object]:
    return cast(dict[str, object], get_type_hints(schema, include_extras=True))


@lru_cache(maxsize=None)
def record_field_names(schema: type) -> tuple[str, ...]:
    return tuple(member.name for member in fields(schema))


def old_machine_permission(record: dict[str, object]) -> dict[str, object]:
    """Read a machine permission saved before the one-machine pin (List 2602).

    The old record has no end time, so its grant time is its end.
    An unused one ends at its next read; a taken one keeps its run until the run ends.
    """
    machines = record.get("machines")
    granted = record.get("granted_at")
    if not isinstance(machines, list) or len(cast(list[object], machines)) != 1 or not isinstance(granted, int | float):
        raise ValueError(f"old machine permission of {record.get('member')} names {machines!r}, not one machine")
    kept = {name: value for name, value in record.items() if name not in ("machines", "granted_at")}
    return {**kept, "machine": cast(list[object], machines)[0], "until": float(granted)}


# The record of a run with no AWS pin.
NO_PIN_RECORD = {"kind": "GatePin", "box_type": {"kind": "Unpinned"}, "region": {"kind": "Unpinned"}}


def wire_record(schema: type, record: dict[str, object], *, writing: bool) -> dict[str, object]:
    """Keep existing wire fields compatible with the pinned client."""
    if (not writing and schema.__module__ == "scripts.build_queue.admission_wire"
            and schema.__name__ == "MachinePermission" and "machines" in record):
        record = old_machine_permission(record)
    if (writing and schema.__module__ == "scripts.build_queue.admission_wire"
            and schema.__name__ == "MachinePermission" and record.get("older") == []):
        # A permission with no run in line at its grant keeps the state format from before L2602 part b.
        del record["older"]
    if (writing and schema.__module__ == "scripts.build_queue.admission_wire"
            and schema.__name__ == "MachinePermission" and record.get("pinned") == {"kind": "NoRun"}):
        # A permission that pinned no waiting run keeps the state format from before the pinned field.
        del record["pinned"]
    if (writing and schema.__module__ == "scripts.build_queue.admission_wire"
            and schema.__name__ == "MachinePermission" and record.get("without_place") == []):
        # A permission that applies to each run keeps the state format from before List 6427.
        del record["without_place"]
    if writing and "job" in record and record["job"] == {"kind": "GateJobNotRecorded"}:
        del record["job"]
    if writing and record.get("aws_only") == NO_PIN_RECORD:
        # A run with no AWS pin keeps the wire shape from before List 2760 phase B.
        del record["aws_only"]
    if (schema.__module__ == "scripts.build_queue.placement"
            and schema.__name__ in ("PlacementAssignment", "PlacementConstraints")):
        source = record.get("source_identity", record.get("source_key"))
        if writing:
            assert isinstance(source, dict)
            identity = cast(dict[str, object], source)
            return {**record, "source_identity": identity, "source_key": identity.get("key", "")}
        legacy = record.get("source_key")
        if (isinstance(legacy, str) and isinstance(source, dict)
                and cast(dict[str, object], source).get("key", "") != legacy):
            source = legacy
        if isinstance(source, str):
            source = ({"kind": "SourceKeyKnown", "key": source} if source else
                      {"kind": "SourceKeyUnavailable", "reason": "older request has no source key"})
        return {**record, "source_key": source}
    if writing and record.get("verify") == {"kind": "NotVerifyCall"}:
        del record["verify"]
    if (not writing and schema.__module__ == "scripts.build_queue.admission_wire" and schema.__name__ == "Identity"
            and "asked" in record):
        # No caller names a machine; an older record's asked field has no reader (L2602 part a).
        record = {key: value for key, value in record.items() if key != "asked"}
    if writing and schema.__name__ == "MergeTestRun" and record.get("first") == {"kind": "NotMergeFirst"}:
        # A merge test with no Merge first order keeps the wire shape of the readers from before List 408.
        del record["first"]
    # A request with no fact, no parent reservation or no AWS pin keeps the wire shape from before List 2760 phase B.
    if writing and record.get("facts") == []:
        del record["facts"]
    if writing and record.get("reservation") == {"kind": "NoParentReservation"}:
        del record["reservation"]
    if not writing and schema.__module__ == "scripts.build_queue.placement" and schema.__name__ == "GateTargets":
        # No caller names a gate target; an older record's mark has no reader (L2602 part a).
        record = {key: value for key, value in record.items() if key != "caller_supplied"}
    if not writing and schema.__name__ == "ServiceState":
        # No run asks a producer for a machine; an older state's asks and refusals have no reader (L2602 part a).
        record = {key: value for key, value in record.items() if key not in ("machine_asks", "machine_refusals")}
        # An older state holds one off-switch reading, of the M2 (List 2782).
        older = record.pop("mac_off_reading", None)
        if isinstance(older, dict) and cast(dict[str, object], older).get("kind") == "MacOffReading":
            _ = record.setdefault("mac_off_readings", {"mac": cast(dict[str, object], older)})
    if not writing and schema.__name__ == "PlacementRequest":
        # The queue reads the configuration itself at each pass; an older record's mark has no reader (List 2760).
        record = {key: value for key, value in record.items() if key != "local_from_configuration"}
    if (writing and schema.__name__ in ("MemoryPressure", "NeedsMemory")
            and record.get("attempt") == {"kind": "FirstAttempt"}):
        # A first attempt keeps the wire shape of the readers from before List 888.
        del record["attempt"]
    if (writing and schema.__module__ == "scripts.build_queue.admission_wire" and schema.__name__ == "Identity"
            and record.get("what") == ""):
        # An identity with no caller text keeps the wire shape of the clients from before the what field.
        del record["what"]
    if (writing and schema.__module__ == "scripts.build_queue.admission_wire" and schema.__name__ == "Identity"
            and record.get("replaces") == []):
        # A run that replaces no waiting run keeps the wire shape of the readers from before List 590.
        del record["replaces"]
    if writing and schema.__name__ == "KnownPlacementStatus":
        # A status reply carries the launch facts only when the caller asks for them.
        if record.get("permission") == {"kind": "LaunchPermissionNotReported"}:
            del record["permission"]
        if record.get("report") == {"kind": "NoTerminalReport"}:
            del record["report"]
    if writing and schema.__name__ in ("QueueRead", "CloudQueueRead"):
        ranked = cast(list[list[object]], record["ordered"])
        record["ordered"] = [[path, legacy_ranked_waiter(cast(dict[str, object], row))] for path, row in ranked]
    if schema.__module__ == "scripts.build_queue.admission_records":
        if writing and schema.__name__ == "QueueInputs":
            # Pinned clients require this inactive field in the wire record.
            record = {**record, "override": {"kind": "NoHeadAdmissionOverride"}}
        elif writing and schema.__name__ == "HeadExplanation":
            # Pinned clients require this field after List 408 removes priority.
            record["has_priority"] = False
        elif writing and schema.__name__ == "QueueExplanation":
            record["ordered"] = [legacy_ranked_waiter(row) for row in cast(list[dict[str, object]], record["ordered"])]
        elif writing and schema.__name__ == "MemoryRoom":
            # Pinned clients require the cap field with the value that they read before the display owned the cap.
            # Remove when no pinned client of the older form is left.
            record = {**record, "cap": pinned_client_cap(record)}
        elif not writing and schema.__name__ == "QueueInputs":
            record = recover_slot_callers(record)
        elif writing and schema.__name__ == "HomeHeld" and record["words"] == {"kind": "WordsNotRecorded"}:
            del record["words"]
        elif schema.__name__ == "BetweenStepsSlot":
            if writing:
                lifetime = cast(dict[str, object], record.pop("lifetime"))
                # Preserve the saved deadline field and the separate step plan field.
                if lifetime["kind"] == "PlannedHold":
                    record["expires_at"] = lifetime["ended_at"]
                    record["plan"] = lifetime["plan"]
                else:
                    record["expires_at"] = lifetime["expires_at"]
                if record.get("ended_peak") == 0:
                    del record["ended_peak"]
                if record.get("queue_place") == {"kind": "HoldQueuePlaceNotRecorded"}:
                    del record["queue_place"]
                if record.get("first_step_handoff") is False:
                    del record["first_step_handoff"]
            else:
                plan = record.get("plan")
                plan_fields = cast(dict[str, object], plan) if isinstance(plan, dict) else {}
                if "expires_at" not in record:
                    raise ValueError("between-steps slot has no expires_at")
                saved_time = record["expires_at"]
                if "plan" not in record or plan_fields.get("kind") == "NoStepPlan":
                    lifetime = {"kind": "TimedHold", "expires_at": saved_time}
                else:
                    lifetime = {"kind": "PlannedHold", "ended_at": saved_time, "plan": record["plan"]}
                identity = ended_step_facts(record.get("identity", {"kind": "HoldPredatesStepFacts"}))
                record = {**record, "identity": identity, "lifetime": lifetime}
        elif schema.__name__ == "RunningStep":
            if writing and record.get("trace_id") == "":
                del record["trace_id"]
            if writing and isinstance(guest := record.get("confirmed_guest"), dict):
                # Keep the confirmation and count fields for older readers.
                fields = cast(dict[str, object], guest)
                record["confirmed_guest_run"] = {"target": "mac-linux", "attempt": fields["attempt"]}
                if type(vcpus := fields.get("vcpus")) is int:
                    record["guest_vcpus"] = vcpus
            elif not writing and "confirmed_guest" not in record and (legacy := record.get("confirmed_guest_run")) is not None:
                if not isinstance(legacy, dict):
                    raise ValueError("invalid confirmed guest attempt")
                fields = cast(dict[str, object], legacy)
                attempt = fields.get("attempt")
                if fields.get("target") != "mac-linux" or not isinstance(attempt, str) or not attempt:
                    raise ValueError("invalid confirmed guest attempt")
                record = {**record, "confirmed_guest": {"kind": "ConfirmedGuest", "attempt": attempt}}
            if (not writing and isinstance(guest := record.get("confirmed_guest"), dict)
                    and type(vcpus := record.get("guest_vcpus")) is int and vcpus > 0):
                fields = cast(dict[str, object], guest)
                if "vcpus" not in fields:
                    record = {**record, "confirmed_guest": {**fields, "vcpus": vcpus}}
    if schema.__module__ == "scripts.build_queue.admission_records" and "running" in record:
        if writing:
            running = record["running"]
            assert isinstance(running, list)
            rows = cast(list[object], running)
            local_rows = [row for row in rows if not remote_memory_row(row)]
            if len(local_rows) != len(rows):
                return {**record, "running": local_rows, "running_with_remote": rows}
        elif "running_with_remote" in record:
            return {**record, "running": record["running_with_remote"]}
    return record


def legacy_ranked_waiter(row: dict[str, object]) -> dict[str, object]:
    """Supply the normal order tag that pinned readers require."""
    return {**row, "order": {"kind": "NormalOrder"}}


def pinned_client_cap(room: dict[str, object]) -> object:
    """Return the cap that pinned clients read: the unread runs, or the number without other build tools."""
    runs = room["runs"]
    assert isinstance(runs, list)
    unread: list[object] = []
    for hold in cast(list[dict[str, object]], runs):
        memory = cast(dict[str, object], hold["memory"])
        if cast(dict[str, object], memory["use"])["kind"] == "RunUseUnavailable":
            unread.append(memory)
    if unread:
        return {"kind": "CapUnavailable", "runs": unread}
    used, ci_use, available, safety, demand = (cast(int, room[name]) for name in (
        "used", "ci_use", "available", "safety", "agent_swap_demand"))
    return max(0, used + ci_use + available - safety - demand)


def ended_step_facts(value: object) -> object:
    """Recover the facts that an older name record retained."""
    if not isinstance(value, dict):
        return value
    identity = cast(dict[str, object], value)
    if identity.get("kind") != "EndedStepIdentity":
        return identity
    name, source = identity["name"], identity["source"]
    absent = {"kind": "EndedStepFactNotRecorded"}
    return {"kind": "EndedStepFacts", "step": name if source in ("step", "script") else absent,
            "package": {"kind": "PackageNotRecorded"}, "project": name if source == "repository" else absent,
            "folder": absent, "staff_id": identity["staff_id"],
            **({"caller_name": identity["caller_name"]} if "caller_name" in identity else {})}


def public_queue_text(value: object) -> str:
    """Return a usable queue name."""
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    if text in ("", "-", "–", "—", "owner not recorded", UNKNOWN_CALLER) or "$" in text:
        return ""
    return "" if RAW_ID.search(text) else text


class QueueNameFormatter(Formatter):
    """Read only usable named fields in a queue name template."""

    @override
    def get_field(self, field_name: str, args: Sequence[object],
                  kwargs: Mapping[str, object]) -> tuple[str, str]:
        name = public_queue_text(kwargs.get(field_name))
        if not name:
            raise ValueError(f"unusable queue name field {field_name}")
        return name, field_name


_QUEUE_NAME_FORMATTER = QueueNameFormatter()


def format_queue_name(template: str, **fields: str) -> str:
    """Return a usable label when every referenced field is usable."""
    try:
        return public_queue_text(_QUEUE_NAME_FORMATTER.vformat(template, (), fields))
    except (ValueError, KeyError, IndexError):
        return ""


def select_queue_name(*candidates: object) -> str:
    """Use the first usable name or return the fallback label."""
    return next((name for value in candidates if (name := public_queue_text(value))), UNKNOWN_CALLER)


ROW_SEPARATOR = ": "


def row_text(owner: object, what: object) -> str:
    """Name a queue row `<owner>: <what>`: who started the work, then what it does.

    An unusable owner shows the unknown caller label; an unusable or repeated what shows the owner alone."""
    shown_owner, shown_what = select_queue_name(owner), public_queue_text(what)
    return shown_owner + ROW_SEPARATOR + shown_what if shown_what and shown_what != shown_owner else shown_owner


def owner_name(identity: UnitLabels | None, unit: str, *later: str) -> str:
    """Name who started the work: a unit, the staff showrunner or session, then each later name in order."""
    showrunner = public_queue_text(identity.showrunner) if identity is not None else ""
    for candidate in (unit, identity.unit if identity is not None else ""):
        shown = public_queue_text(candidate)
        if showrunner:
            shown = public_queue_text(shown.removeprefix(showrunner + "-"))
        if shown:
            return shown
    staff_owner = public_queue_text(identity.owner_text) if identity is not None else ""
    return staff_owner or next((shown for name in later if (shown := public_queue_text(name))), "")


def row_what(what: str, step: str) -> str:
    """What the work does: the caller's own usable text, such as the mac_queue_run --what text, or else the step."""
    return public_queue_text(what) or step


def wait_line_name(unit: str, caller: str, folder: str, step: str, *, identity: UnitLabels | None = None,
                   fallback_name: str = "") -> str:
    """Name a waiting step `<owner>: <step>`; owner_name picks the owner, then the folder name, then the fallback."""
    return row_text(owner_name(identity, unit, caller, Path(folder).name, fallback_name), step)


def ci_label(template: str, runner: str, job: str) -> str:
    """Use the complete CI label or the generic CI name."""
    return select_queue_name(format_queue_name(template, runner=runner, job=job), "hana CI")


def ci_showrunner(template: str) -> str:
    """Read the showrunner before CI in the configured label."""
    owner, separator, detail = template.partition(" CI")
    return public_queue_text(owner) if separator and (not detail or detail[0].isspace()) else ""


def resolve_queue_caller(*, stored_caller: object, reservation_caller: object = "", staff_caller: object = "") -> str:
    """Select the recorded caller, the reservation caller, or the staff member."""
    return select_queue_name(stored_caller, reservation_caller, staff_caller)


def recover_slot_callers(record: dict[str, object]) -> dict[str, object]:
    """Recover names from reservations or fixed staff IDs."""
    slots, reservations = record.get("slots"), record.get("reservations")
    if not isinstance(slots, list) or not slots:
        return record
    members = _READ_STAFF.get()
    callers: dict[str, str] = {}
    if isinstance(reservations, list):
        for value in cast(list[object], reservations):
            if not isinstance(value, dict):
                continue
            reservation = cast(dict[str, object], value)
            key = reservation.get("reservation_id")
            identity = reservation.get("queue_waiter", reservation)
            if isinstance(key, str) and isinstance(identity, dict):
                name = public_queue_text(cast(dict[str, object], identity).get("session_name"))
                if name:
                    callers[key] = name

    def recover(value: object) -> object:
        if not isinstance(value, dict):
            return value
        slot = cast(dict[str, object], value)
        if slot.get("kind") == "ContinuationSlot":
            return {**slot, "slot": recover(slot["slot"])}
        if slot.get("kind") != "BetweenStepsSlot":
            return slot
        identity = ended_step_facts(slot.get("identity"))
        if not isinstance(identity, dict):
            return slot
        facts = cast(dict[str, object], identity)
        if facts.get("kind") != "EndedStepFacts":
            return slot
        stored = public_queue_text(facts.get("caller_name"))
        key = slot.get("reservation")
        name = callers.get(key, "") if isinstance(key, str) else ""
        staff_id = facts.get("staff_id")
        member = (members.by_id(cast("StaffId", staff_id))
                  if not (stored or name) and members is not None and isinstance(staff_id, str) else None)
        if members is None and not (stored or name):
            return slot
        caller = resolve_queue_caller(stored_caller=stored, reservation_caller=name,
                                      staff_caller=member.name if member is not None else "")
        return slot if caller == facts.get("caller_name") else {**slot, "identity": {**facts, "caller_name": caller}}

    return {**record, "slots": [recover(slot) for slot in cast(list[object], slots)]}


def remote_memory_row(value: object) -> bool:
    """Identify remote rows that the pinned memory schema cannot represent."""
    if not isinstance(value, dict):
        return False
    row = cast(dict[str, object], value)
    step = row.get("step") if row.get("kind") == "ExplainedRunningStep" else row
    if not isinstance(step, dict):
        return False
    measured = cast(dict[str, object], step).get("measured")
    return (isinstance(measured, dict)
            and cast(dict[str, object], measured).get("kind") == "RemoteMemoryUnavailable")


def legacy_pressure_shape(record: dict[str, object]) -> dict[str, object]:
    # Older clients at 7fdfd9a6a require the old pressure shape.
    if record["kind"] == "PressurePolicy":
        return {**record, "swap_used_limit": 0.0}
    if record["kind"] == "MemoryPressure" and record.get("condition") == "some":
        return {**record, "condition": "swap"}
    return record


GPU_SLOT_SUFFIX = "_gpu_slot"
HOME_HOLD_SUFFIX = "_home_hold"
# Records written before List 846 keep the home hold wait under this suffix.
OLD_HOME_HOLD_SUFFIX = "_natedev_hold"
CARGO_FOLDER_SUFFIX = "_cargo_folder"
BUILD_SPACE_SUFFIX = "_build_space"
RUN_LIMIT_SUFFIX = "_run_limit"
MACHINE_CHOICE_SUFFIX = "_machine_choice"
EXCLUDED_TARGETS_SUFFIX = "_excluded_targets"
LEGACY_WAIT_SUFFIXES = (GPU_SLOT_SUFFIX, HOME_HOLD_SUFFIX, OLD_HOME_HOLD_SUFFIX, CARGO_FOLDER_SUFFIX, BUILD_SPACE_SUFFIX,
                        RUN_LIMIT_SUFFIX, MACHINE_CHOICE_SUFFIX, EXCLUDED_TARGETS_SUFFIX)
# Records written before List 846 carry the old kind of a renamed record class.
# A Mac queue run saved before List 2602 named the Mac; it now asks for any macOS target.
OLD_RECORD_KINDS = {"NatedevHeld": "HomeHeld", "MacQueueRoute": "MacOnly"}


@lru_cache(maxsize=None)
def wait_reason_fields(schema: type) -> frozenset[str]:
    """Name the fields that accept a wait behind the head, so an older client reads a newer wait there."""
    return frozenset(name for name, hint in snapshot_fields(schema).items()
                     if any(getattr(variant, "__name__", "") == "BehindHead" for variant in cast(tuple[object, ...], get_args(hint))))


def legacy_holders(wait: dict[str, object]) -> str:
    """Name the holders of a newer wait in its older shape, as the wait line does (List 2862)."""
    holders = wait.get("holders")
    return ": " + ", ".join(str(name) for name in cast(list[object], holders)) if isinstance(holders, list) and holders else ""


def legacy_wait_shape(schema: type, record: dict[str, object]) -> dict[str, object]:
    """Write each newer wait as a wait behind the head, with the newer wait beside it.

    Clients at 7fdfd9a6a have no GPU slot wait. The CI client pinned at bbc8803f4 has no natedev hold wait,
    and it refuses its step on a wait that it cannot read. No pinned client has the machine choice wait of a queue row.
    """
    shaped = dict(record)
    for key in wait_reason_fields(schema):
        item = record.get(key)
        if not isinstance(item, dict):
            continue
        wait = cast(dict[str, object], item)
        if wait.get("kind") == "GpuSlotWait":
            head, suffix = f"the GPU test slot ({wait['used']} of {wait['slots']} in use{legacy_holders(wait)})", GPU_SLOT_SUFFIX
        elif wait.get("kind") == "RunLimitWait":
            head = f"{wait['used']} of {wait['limit']} {wait['repository']} runs on {wait['machine']}{legacy_holders(wait)}"
            suffix = RUN_LIMIT_SUFFIX
        elif wait.get("kind") == "HomeHeld":
            head, suffix = f"the natedev hold by {wait['holder']} for {wait['purpose']}", HOME_HOLD_SUFFIX
        elif wait.get("kind") == "CargoFolderWait":
            head, suffix = f"the build in the same Cargo folder{legacy_holders(wait)}", CARGO_FOLDER_SUFFIX
        elif wait.get("kind") in ("BuildSpaceLow", "BuildSpaceUnreadable"):
            head, suffix = "the build space floor", BUILD_SPACE_SUFFIX
        elif wait.get("kind") == "MachineChoiceWait":
            head, suffix = "a machine choice", MACHINE_CHOICE_SUFFIX
        elif wait.get("kind") == "AllTargetsExcluded":
            head, suffix = "an available target", EXCLUDED_TARGETS_SUFFIX
        else:
            continue
        shaped[key] = {"kind": "BehindHead", "head_name": head, "joined_at": 0.0, "head_session_id": ""}
        shaped[key + suffix] = wait
    return shaped


def current_wait_shape(record: dict[str, object]) -> dict[str, object]:
    """Restore each newer wait that the writer kept beside its older shape."""
    shaped = dict(record)
    for key, item in record.items():
        for suffix in LEGACY_WAIT_SUFFIXES:
            if key.endswith(suffix) and key.removesuffix(suffix) in record:
                shaped[key.removesuffix(suffix)] = item
                del shaped[key]
    return shaped


def _mac_outage_enum(schema: object) -> TypeGuard[type[Enum]]:
    # The AWS box can load this codec without the placement module.
    return (isinstance(schema, type) and schema.__name__ == "MacOutage"
            and schema.__module__ == "scripts.build_queue.placement" and issubclass(schema, Enum))


@lru_cache(maxsize=None)
def _field_values(schema: type) -> Callable[[object], tuple[object, ...]]:
    """Read all field values of a record of the schema in one call."""
    names = record_field_names(schema)
    if len(names) > 1:
        return cast(Callable[[object], tuple[object, ...]], attrgetter(*names))
    if names:
        read = cast(Callable[[object], object], attrgetter(names[0]))
        return lambda item: (read(item),)
    return lambda _item: ()


# A value of one of these exact types is its own snapshot.
_PLAIN_TYPES: frozenset[type] = frozenset({str, int, float, bool, type(None)})


def snapshot_value(value: object) -> object:
    """Convert each shared record once within this encoding."""
    converted: dict[int, object] = {}

    def convert(item: object) -> object:
        kind = type(item)
        if kind in _PLAIN_TYPES:
            return item
        identity = id(item)
        if identity in converted:
            return converted[identity]
        # A plain dict or list takes the Mapping or list branch below; these exact type checks come first.
        if kind is dict:
            result: object = {key: convert(value) for key, value in cast(dict[str, object], item).items()}
        elif kind is list:
            result = [convert(value) for value in cast(list[object], item)]
        elif isinstance(item, Path):
            result = str(item)
        elif isinstance(item, Enum) and _mac_outage_enum(kind):
            result = item.name
        elif isinstance(item, hold_words.HoldWords):
            result = hold_words.words_record(item)
        # The same test as is_dataclass on an instance, with no call.
        elif hasattr(kind, "__dataclass_fields__"):
            result = legacy_wait_shape(kind, legacy_pressure_shape(wire_record(kind,
                {"kind": kind.__name__, **{name: convert(field) for name, field
                 in zip(record_field_names(kind), _field_values(kind)(item))}}, writing=True)))
        elif isinstance(item, Mapping):
            result = {key: convert(value) for key, value in cast(Mapping[str, object], item).items()}
        elif isinstance(item, frozenset):
            result = [convert(value) for value in sorted(cast(frozenset[str], item))]
        elif isinstance(item, (tuple, list)):
            result = [convert(value) for value in cast(tuple[object, ...] | list[object], item)]
        else:
            return item
        converted[identity] = result
        return result

    return convert(value)


EXACT_SCALARS: tuple[object, ...] = (str, int, bool)


@lru_cache(maxsize=None)
def exact_scalars(schema: object) -> frozenset[object]:
    """Name the scalar types that a schema takes unchanged by exact type; a float still needs its finite check."""
    if schema in EXACT_SCALARS:
        return frozenset({schema})
    origin = get_origin(schema)
    variants = cast(tuple[object, ...], get_args(schema))
    if (origin is UnionType or origin is LITERAL_UNION_ORIGIN) and Path not in variants:
        return frozenset(variant for variant in variants if variant in EXACT_SCALARS)
    return frozenset()


def parse_scalar(value: object, schema: type) -> object:
    """Accept a value of the scalar type, or an int for a float; refuse a value that is not finite."""
    valid = type(value) is schema or schema is float and type(value) is int
    if not valid or isinstance(value, (int, float)) and not math.isfinite(value):
        raise ValueError("invalid snapshot scalar")
    return value


def parse_snapshot_value(value: object, schema: object) -> object:
    """Validate the wire shape against the same domain fields that the writer serializes."""
    if schema is str or schema is int or schema is float or schema is bool:
        # Profile records hold millions of scalars; this check comes before the typing lookups.
        return parse_scalar(value, schema)
    if isinstance(schema, NewType):
        return parse_snapshot_value(value, schema.__supertype__)
    origin, args = get_origin(schema), cast(tuple[object, ...], get_args(schema))
    if schema is object:
        return value
    if origin is NotRequired:
        return parse_snapshot_value(value, args[0])
    if origin is UnionType or origin is LITERAL_UNION_ORIGIN:
        if type(value) in exact_scalars(schema):
            return value
        for variant in args:
            try:
                return parse_snapshot_value(value, variant)
            except (ValueError, TypeError, KeyError):
                continue
        raise ValueError("invalid snapshot variant")
    if origin is Literal:
        if value not in args:
            raise ValueError("invalid snapshot literal")
        return value
    if schema is type(None):
        if value is not None:
            raise ValueError("invalid snapshot null")
        return None
    if schema is Path:
        return Path(cast(str, parse_snapshot_value(value, str)))
    if schema is hold_words.HoldWords:
        return hold_words.read_words({"words": value})
    if _mac_outage_enum(schema):
        if not isinstance(value, str) or value not in schema.__members__:
            raise ValueError("invalid Mac outage evidence")
        return schema[value]
    if origin in (list, tuple, frozenset, Sequence):
        if not isinstance(value, list):
            raise ValueError("invalid snapshot sequence")
        items = cast(list[object], value)
        if origin in (list, frozenset, Sequence) or len(args) == 2 and args[1] is Ellipsis:
            exact = exact_scalars(args[0])
            parsed = [item if type(item) in exact else parse_snapshot_value(item, args[0]) for item in items]
        else:
            if len(items) != len(args):
                raise ValueError("invalid snapshot tuple")
            parsed = [parse_snapshot_value(item, kind) for item, kind in zip(items, args, strict=True)]
        return parsed if origin in (list, Sequence) else frozenset(parsed) if origin is frozenset else tuple(parsed)
    if origin in (dict, Mapping):
        if not isinstance(value, dict):
            raise ValueError("invalid snapshot mapping")
        return {parse_snapshot_value(key, args[0]): parse_snapshot_value(item, args[1])
                for key, item in cast(dict[str, object], value).items()}
    if not isinstance(schema, type) or not isinstance(value, dict):
        raise ValueError("invalid snapshot record")
    record = cast(dict[str, object], value)
    annotations = snapshot_fields(schema)
    if is_typeddict(schema):
        if any(name not in record and get_origin(kind) is not NotRequired for name, kind in annotations.items()):
            raise ValueError("missing snapshot row field")
        return {name: parse_snapshot_value(item, annotations[name]) for name, item in record.items()
                if name in annotations}
    kind = record.get("kind")
    if not is_dataclass(schema) or OLD_RECORD_KINDS.get(cast(str, kind), kind) != schema.__name__:
        raise ValueError("invalid snapshot record tag")
    record = current_wait_shape(wire_record(schema, record, writing=False))
    if schema.__name__ == "MemoryPressure" and record.get("condition") == "swap":
        record = {**record, "condition": "some"}
    if any(member.name not in record and member.default is MISSING and member.default_factory is MISSING
           for member in fields(schema)):
        raise ValueError("invalid snapshot record fields")
    unused = (acquisition_unused_fields(schema)
              if _READ_POLICY.get() is SnapshotReadPolicy.ACQUISITION_FIELDS else frozenset[str]())
    return cast(Callable[..., object], schema)(**{name: parse_snapshot_value(record[name], kind)
                                                for name, kind in annotations.items() if name in record and name not in unused})
