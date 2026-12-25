"""Store and deliver the notices for one pass."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from collections.abc import Collection, Generator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import timedelta
from enum import Enum, StrEnum
from pathlib import Path
from typing import cast

from scripts.agents import worker_lifecycle
from scripts.direct import pass_record, progress_history
from scripts.lib import atomic_file, scratch, unit_runs
from scripts.message import send, session_send
from scripts.production import staff

REPEAT_MINUTES = 52_596_000
NOTICE_FILES = ".*.pass-notices.jsonseq"
TURN_EVENT = "turn:"


class NoticeKind(StrEnum):
    RESULT = "result"
    STATUS = "status"
    DIAGNOSTIC = "diagnostic"


@dataclass(frozen=True)
class Notice:
    text: str
    sender_native_id: str
    kind: NoticeKind
    transition: str = ""
    source_event_id: str = ""
    settled: bool = False
    legacy_stamp: str = ""
    # A replacement text has its own delivery key, so a send of the earlier text cannot hide it.
    revision: str = ""
    # A busy or uncertain notice sends only while this dispatch delivery stays unconfirmed.
    unconfirmed_delivery: str = ""
    ended: bool = False

    @property
    def ordered_turn(self) -> bool:
        """Only the latest-turn check of the turn end sends this notice."""
        return self.source_event_id.startswith(TURN_EVENT)

    @property
    def busy_dispatch_attempt(self) -> bool:
        """The event identifies one busy dispatch attempt."""
        return self.source_event_id.startswith("busy:")


@dataclass(frozen=True)
class LegacyNoticeStamp:
    saved: str
    incoming: str

    @property
    def matches_replay(self) -> bool:
        return self.saved == self.incoming

    def settled_event(self, notice: Notice) -> Notice:
        if self.matches_replay:
            return replace(notice, settled=True, legacy_stamp=self.saved)
        return Notice(f"Legacy notice {self.saved}", notice.sender_native_id,
                      NoticeKind.STATUS, settled=True, legacy_stamp=self.saved)


class StagedText(Enum):
    FIRST = "keep the first staged text"
    REPLACES_UNSETTLED = "replace a saved text that is not settled"


@dataclass(frozen=True)
class Route:
    instance_id: str
    director_id: staff.StaffId
    worker_name: str


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _path(run: Path, instance: str) -> Path:
    digest = hashlib.sha256(instance.encode()).hexdigest()
    return run / f".{digest}.pass-notices.jsonseq"


def _lock_path(path: Path, purpose: str) -> Path:
    return path.with_suffix(f".{purpose}.lock")


@contextmanager
def _locked(path: Path, purpose: str) -> Generator[None]:
    with _lock_path(path, purpose).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@dataclass(frozen=True)
class PassNotices:
    route: Route
    notices: dict[str, Notice]
    status_replays: dict[str, str]

    @classmethod
    def read(cls, path: Path) -> PassNotices | None:
        try:
            frames = path.read_bytes().split(b"\x1e")
        except FileNotFoundError:
            return None
        record = None
        seen: set[str] = set()
        for frame in frames:
            # A short write cannot complete a frame. The next append starts a new frame.
            if not frame.endswith(b"\n"):
                continue
            fields = pass_record.object_dict(cast(object, json.loads(frame)))
            if fields is None:
                raise ValueError(f"{path}: invalid pass notice frame")
            if isinstance(key := fields.get("settled"), str):
                # The settle frame names the text that was sent. An older frame names no text,
                # so it settles only a first text, never a replacement.
                sent = fields.get("text_sha256")
                if (record is not None and (notice := record.notices.get(key)) is not None
                        and (sent == _digest(notice.text) if sent is not None else not notice.revision)):
                    record.notices[key] = replace(notice, settled=True)
                continue
            if isinstance(key := fields.get("ended"), str):
                if (record is not None and (notice := record.notices.get(key)) is not None
                        and fields.get("text_sha256") == _digest(notice.text)):
                    record.notices[key] = replace(notice, ended=True)
                continue
            route = _read_route(path, fields)
            notices = pass_record.object_dict(fields.get("notices")) or {}
            if record is None:
                record = cls(route, {}, {})
                # Apply the legacy event only to the first complete publication.
                initial = pass_record.object_dict(fields.get("initial")) or {}
                notices = {**initial, **{key: value for key, value in notices.items() if key not in initial}}
            for key, value in notices.items():
                if key in seen:
                    replacement = _read_notice(path, key, value)
                    if (replacement.revision and (saved := record.notices.get(key)) is not None
                            and not saved.settled and not saved.ended and saved.text != replacement.text):
                        record.notices[key] = replacement
                    continue
                seen.add(key)
                notice = _read_notice(path, key, value)
                if notice.kind == NoticeKind.RESULT:
                    record = cls(record.route, {name: entry for name, entry in record.notices.items()
                                                if entry.settled or entry.kind == NoticeKind.DIAGNOSTIC},
                                 record.status_replays)
                record.notices[key] = notice
            replays = pass_record.object_dict(fields.get("status_replays")) or {}
            record.status_replays.update({event: key for event, key in replays.items() if isinstance(key, str)})
        return record


def _read_route(path: Path, fields: dict[str, object]) -> Route:
    route = pass_record.object_dict(fields.get("route")) or {}
    instance, director, worker = (pass_record.string(route.get(field))
                                  for field in ("instance_id", "director_id", "worker_name"))
    if not all((instance, director, worker)) or path != _path(path.parent, instance):
        raise ValueError(f"{path}: invalid pass notice route")
    return Route(instance, staff.StaffId(director), worker)


def _read_notice(path: Path, key: str, value: object) -> Notice:
    fields = pass_record.object_dict(value) or {}
    text = pass_record.string(fields.get("text"))
    sender = pass_record.string(fields.get("sender_native_id"))
    if not text or not sender:
        raise ValueError(f"{path}: incomplete pass notice {key}")
    return Notice(text, sender, NoticeKind(pass_record.string(fields.get("kind"))),
                  pass_record.string(fields.get("transition")), pass_record.string(fields.get("source_event_id")),
                  fields.get("settled") is True, pass_record.string(fields.get("legacy_stamp")),
                  pass_record.string(fields.get("revision")),
                  pass_record.string(fields.get("unconfirmed_delivery")), fields.get("ended") is True)


def _append(path: Path, content: dict[str, object]) -> None:
    frame = b"\x1e" + json.dumps(content).encode() + b"\n"
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        if os.write(descriptor, frame) != len(frame):
            raise OSError(f"{path}: incomplete pass notice write")
        os.fsync(descriptor)
        atomic_file.sync_folder(path.parent)
    finally:
        os.close(descriptor)


def _publish(path: Path, route: Route, notices: dict[str, Notice], *, initial: dict[str, Notice] | None = None) -> None:
    content: dict[str, object] = {"route": asdict(route),
                                 "notices": {key: asdict(notice) for key, notice in notices.items()}}
    if initial:
        content["initial"] = {key: asdict(notice) for key, notice in initial.items()}
    _append(path, content)


def stage_result(run: Path, route: Route, key: str, notice: Notice, *, legacy: LegacyNoticeStamp,
                 staged: StagedText = StagedText.FIRST) -> None:
    path = _path(run, route.instance_id)
    initial = {key if legacy.matches_replay else "status:1": legacy.settled_event(notice)} if legacy.saved else {}
    if staged is StagedText.REPLACES_UNSETTLED:
        notice = replace(notice, revision=_digest(notice.text))
    with _locked(path, "record"):
        _publish(path, route, {key: notice}, initial=initial)


def stage_status(run: Path, route: Route, notice: Notice, *, legacy: LegacyNoticeStamp) -> str:
    """Save a status transition and return its event ID."""
    path = _path(run, route.instance_id)
    with _locked(path, "record"):
        record = PassNotices.read(path)
        if record is None and legacy.saved:
            imported = {"status:1": legacy.settled_event(notice)}
            if not legacy.matches_replay:
                imported["status:2"] = notice
            _publish(path, route, imported)
            return "status:1" if legacy.matches_replay else "status:2"
        saved = {} if record is None else record.notices
        if any(entry.kind == NoticeKind.RESULT and not key.startswith("detached-result:")
               for key, entry in saved.items()):
            return ""
        statuses = [(key, entry) for key, entry in saved.items() if entry.kind == NoticeKind.STATUS]
        replay_key = "" if record is None else record.status_replays.get(notice.source_event_id, "")
        for key, entry in statuses:
            if key == replay_key or notice.source_event_id and entry.source_event_id == notice.source_event_id:
                return key
            if entry.legacy_stamp == legacy.incoming and (not entry.source_event_id or not notice.source_event_id):
                return key
        if (statuses and not notice.busy_dispatch_attempt and not statuses[-1][1].busy_dispatch_attempt
                and statuses[-1][1].transition == notice.transition):
            key = statuses[-1][0]
            if notice.source_event_id:
                _append(path, {"route": asdict(route), "status_replays": {notice.source_event_id: key}})
            return key
        key = f"status:{len(statuses) + 1}"
        _publish(path, route, {key: notice})
        return key


def _diagnostics(sender: str, messages: dict[str, bool]) -> dict[str, Notice]:
    return {f"diagnostic:{_digest(text)}":
            Notice(text, sender, NoticeKind.DIAGNOSTIC, settled=settled)
            for text, settled in messages.items()}


def stage_diagnostics(run: Path, route: Route, sender: str, messages: Collection[str]) -> tuple[str, ...]:
    if not messages:
        return ()
    path = _path(run, route.instance_id)
    notices = _diagnostics(sender, dict.fromkeys(messages, False))
    with _locked(path, "record"):
        _publish(path, route, notices)
    return tuple(notices)


def _legacy_diagnostics(path: Path) -> Path:
    return path.with_name(path.name.replace(".pass-notices.jsonseq", ".completion-diagnostics.json"))


def has_legacy_diagnostics(run: Path, instance: str) -> bool:
    return _legacy_diagnostics(_path(run, instance)).is_file()


def stage_ended_run_result(run: Path, route: Route, sender: str, run_id: str, message: str) -> str:
    """Keep one director notice for a detached run after its pass ends."""
    path = _path(run, route.instance_id)
    key = f"detached-result:{run_id}"
    ending = f"\n\nThe worker pass {route.instance_id} has ended."
    with _locked(path, "record"):
        saved = PassNotices.read(path)
        if saved is not None:
            if saved.route.director_id != route.director_id:
                raise ValueError("the pass notice recipient changed")
            if key in saved.notices:
                return key
            for old_key, notice in saved.notices.items():
                if (old_key.startswith("diagnostic:") and notice.text.startswith(f"Detached run: {run_id}\n")
                        and notice.text.endswith(ending)):
                    return old_key
        _publish(path, route, {key: Notice(message + ending, sender, NoticeKind.DIAGNOSTIC)})
    return key


def import_legacy_diagnostics(run: Path, route: Route, sender: str) -> None:
    path = _path(run, route.instance_id)
    legacy = _legacy_diagnostics(path)
    if not legacy.is_file():
        return
    with _locked(path, "record"):
        notices = _diagnostics(sender, {text: settled is True for text, settled in
                                        worker_lifecycle.read_json_object(legacy).items()})
        if notices:
            _publish(path, route, notices)
            legacy.unlink(missing_ok=True)


def _delivery_key(route: Route, key: str, notice: Notice) -> str:
    first = f"worker-completion:{route.instance_id}:{key}"
    return f"{first}:{notice.revision}" if notice.revision else first


def _received(route: Route, key: str, notice: Notice) -> bool:
    message = send.Message(send.staff_queue_key(route.director_id), route.worker_name, "", "",
                           _delivery_key(route, key, notice))
    return send.confirmed_skip(message, timedelta(minutes=REPEAT_MINUTES), send.now()) is not None


def _completion_scratch_path(run: Path, instance: str) -> Path:
    digest = hashlib.sha256(instance.encode()).hexdigest()
    return run / f".{digest}.completion-scratch.json"


def save_completion_scratch(run: Path, instance: str, retained: list[scratch.KeptFolder]) -> None:
    if not retained:
        return
    path = _completion_scratch_path(run, instance)
    saved = worker_lifecycle.read_json_object(path)
    updated = saved | {str(folder.path.parent.resolve() / folder.path.name): folder.reason for folder in retained}
    if updated != saved:
        atomic_file.write_text_atomic(path, json.dumps(updated))


def _completion_text(run: Path, instance: str, saved_text: str) -> str:
    path = _completion_scratch_path(run, instance)
    lines = [line for line in saved_text.split("\n") if not scratch.is_retained_task_folder_notice(line)]
    for name, reason in worker_lifecycle.read_json_object(path).items():
        folder = Path(name)
        if not folder.is_absolute() or not isinstance(reason, str):
            raise worker_lifecycle.WorkerStateUnreadable(path, f"invalid retained folder entry {name!r}")
        try:
            _ = folder.lstat()
        except FileNotFoundError:
            continue
        lines.append(scratch.retained_task_folder_notice(folder, reason))
    return "\n".join(lines)


def _send(run: Path, route: Route, key: str, notice: Notice) -> send.Result:
    director = staff.snapshot().by_id(route.director_id)
    if director is None:
        raise ValueError(f"{route.director_id}: notice recipient is not in staff")
    prefix = "codex:" if isinstance(staff.backend(director), staff.CodexBackend) else "session:"
    body = (_completion_text(run, route.instance_id, notice.text)
            if notice.kind == NoticeKind.RESULT and key != "stopped" else notice.text)
    if notice.ended:
        separator = "" if body.endswith("\n") else "\n"
        body += f"{separator}{route.worker_name}: the worker conversation ended; this result is final."
    delivery_key = _delivery_key(route, key, notice)
    stamp = send.read_sender_stamp(notice.sender_native_id)
    if director.mailbox_owner == staff.MailboxOwner.CARGO_COURIER:
        # The outbox of the director owns the tries, so this program can end.
        return send.keep_failed_worker_notice(route.director_id, route.worker_name, body, stamp, delivery_key)
    options = send.parse(session_send.send_arguments(
        "--to", prefix + str(director.current_session), "--from", route.worker_name,
        "--text", body, "--key", delivery_key,
        "--recipient-key", send.staff_queue_key(route.director_id),
        "--repeat-minutes", str(REPEAT_MINUTES), urgent=False,
    ))
    result = send.send(options._replace(sender_origin=send.ForwardedSender(stamp),
                                        shown_sender=send.ShownSender(route.worker_name)))
    if result.outcome == "failed" and result.detail == send.RELAY_FAILED:
        return send.keep_failed_worker_notice(route.director_id, route.worker_name, body, stamp, delivery_key)
    return result


def _settle(path: Path, key: str, notice: Notice) -> None:
    with _locked(path, "record"):
        _append(path, {"settled": key, "text_sha256": _digest(notice.text)})


def _result_worker_ended(run: Path, route: Route, notice: Notice) -> bool:
    match send.read_sender_stamp(notice.sender_native_id):
        case send.CodexSender(thread_id=session) | send.ClaudeSender(session_id=session):
            pass
        case send.UnavailableSender():
            session = ""
    membership = staff.snapshot()
    passed = progress_history.pass_for_finalization(run, route.instance_id)
    identity = pass_record.string(passed.get("worker_id"))
    if not identity and not session:
        return False
    row = membership.by_id(staff.StaffId(identity)) if identity else membership.by_current_session(session)
    return row is None or isinstance(row.exited, staff.Exited) or bool(session and row.current_session != session)


def _mark_ended(path: Path, key: str, notice: Notice) -> bool:
    with _locked(path, "record"):
        record = PassNotices.read(path)
        if record is None or record.notices.get(key) != notice:
            return False
        _append(path, {"ended": key, "text_sha256": _digest(notice.text)})
        return True


def read(run: Path, instance: str) -> PassNotices | None:
    return PassNotices.read(_path(run, instance))


def is_settled(run: Path, instance: str, key: str) -> bool:
    record = read(run, instance)
    return record is not None and (notice := record.notices.get(key)) is not None and notice.settled


def _unsettled(path: Path, keys: Collection[str]) -> bool:
    with _locked(path, "record"):
        record = PassNotices.read(path)
    return record is not None and any((notice := record.notices.get(key)) is not None and not notice.settled
                                      for key in keys)


def _deliver(path: Path, keys: Collection[str], *, retry: bool = False) -> None:
    # A settled notice takes no delivery lock, so a recovery inside a send cannot wait on that send.
    if not _unsettled(path, keys):
        return
    # Keep transport outside the record lock so a new assignment can save its state.
    with _locked(path, "delivery"):
        _deliver_held(path, keys, retry=retry)


def _report_retry_error(path: Path, error: BaseException) -> None:
    reason = error.reason if isinstance(error, send.RecipientResolutionFailed) else str(error)
    unit_runs.report_anomaly(" ".join(f"anomaly: {path}: pass notice retry failed: {reason}".splitlines()))


def _deliver_held(path: Path, keys: Collection[str], *, retry: bool = False) -> None:
    status_blocked = False
    for key in keys:
        with _locked(path, "record"):
            record = PassNotices.read(path)
        if record is None or (notice := record.notices.get(key)) is None or notice.settled:
            continue
        if status_blocked and notice.kind == NoticeKind.STATUS:
            continue
        try:
            if notice.unconfirmed_delivery and not progress_history.dispatch_delivery_pending(
                    path.parent, record.route.instance_id, notice.unconfirmed_delivery):
                _settle(path, key, notice)
                continue
            if not (retry or notice.ended) or not _received(record.route, key, notice):
                outgoing = notice
                ended = notice.ended or (retry and notice.kind == NoticeKind.RESULT
                                         and _result_worker_ended(path.parent, record.route, notice))
                if ended:
                    if not notice.ended and not _mark_ended(path, key, notice):
                        continue
                    outgoing = replace(notice, ended=True)
                result = _send(path.parent, record.route, key, outgoing)
                if not isinstance(result, send.RepeatGuardHeld) and result.outcome not in ("sent", "skipped", "queued", "kept"):
                    if result.outcome == "held" and notice.kind == NoticeKind.DIAGNOSTIC:
                        continue
                    raise ValueError(result.detail)
            _settle(path, key, notice)
        except (OSError, ValueError, staff.StaffRefused, send.RecipientResolutionFailed) as error:
            if not retry:
                raise
            status_blocked |= notice.kind == NoticeKind.STATUS
            _report_retry_error(path, error)


def deliver(run: Path, instance: str, keys: Collection[str]) -> None:
    if keys:
        _deliver(_path(run, instance), keys)


def deliver_status(run: Path, instance: str, event: str) -> None:
    record = read(run, instance)
    if record is None or event not in record.notices:
        return
    pending: list[str] = []
    for key, notice in record.notices.items():
        if notice.kind == NoticeKind.STATUS and not notice.settled and (key == event or not notice.ordered_turn):
            pending.append(key)
        if key == event:
            break
    deliver(run, instance, pending)


def retry_result(run: Path, instance: str, event: str) -> None:
    _deliver(_path(run, instance), (event,), retry=True)


def _pending_diagnostics(path: Path) -> tuple[str, ...]:
    record = PassNotices.read(path)
    if record is None:
        return ()
    return tuple(key for key, notice in record.notices.items()
                 if notice.kind == NoticeKind.DIAGNOSTIC and not notice.settled)


class DiagnosticsDelivery(Enum):
    SETTLED = "every diagnostic of the pass is settled"
    PENDING = "a diagnostic of the pass waits for delivery"


class BusyDelivery(Enum):
    WAIT = "wait for a delivery in progress"
    LEAVE_PENDING = "leave the diagnostics pending while another delivery runs"


def deliver_diagnostics(run: Path, instance: str, *, busy: BusyDelivery = BusyDelivery.WAIT) -> DiagnosticsDelivery:
    """Deliver the pending diagnostics of one pass."""
    path = _path(run, instance)
    pending = _pending_diagnostics(path)
    if not pending:
        return DiagnosticsDelivery.SETTLED
    with _lock_path(path, "delivery").open("a") as lock:
        # A notice send can start a recovery before its sender releases the lock.
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (fcntl.LOCK_NB if busy is BusyDelivery.LEAVE_PENDING else 0))
        except BlockingIOError:
            return DiagnosticsDelivery.PENDING
        _deliver_held(path, pending)
    return DiagnosticsDelivery.PENDING if _pending_diagnostics(path) else DiagnosticsDelivery.SETTLED


def retry(run: Path, worker: str = "", *, exclude_instance: str = "",
          retry_excluded_diagnostics: bool = False) -> None:
    for path in run.glob(NOTICE_FILES):
        try:
            record = PassNotices.read(path)
            if record is None or (worker and record.route.worker_name != worker):
                continue
            excluded = record.route.instance_id == exclude_instance
            # The pending-DONE retry of the turn end owns each ordered turn notice.
            pending = tuple(key for key, notice in record.notices.items() if not notice.settled and not notice.ordered_turn
                            and (not excluded or retry_excluded_diagnostics and notice.kind == NoticeKind.DIAGNOSTIC))
            if pending:
                _deliver(path, pending, retry=True)
        except (OSError, ValueError, staff.StaffRefused, send.RecipientResolutionFailed) as error:
            _report_retry_error(path, error)
