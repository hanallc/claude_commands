"""Read List receipts before the timer takes delivery locks."""
from __future__ import annotations

import os
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
from pathlib import Path
from stat import S_ISDIR

from scripts.herdr.worker_panes import TRANSCRIPT_TAIL_CHUNK, reverse_transcript_lines
from scripts.lib import conf, transcripts
from scripts.message import review_hold, send, send_result, sessions
from scripts.production import staff, worker_admission


@dataclass(frozen=True)
class CheckedTranscript:
    status: os.stat_result
    end: int
    head: bytes
    boundary: bytes


def generation(status: os.stat_result) -> tuple[int, ...]:
    return status.st_dev, status.st_ino, status.st_size, status.st_ctime_ns


class ScanStopped(Exception):
    pass


def paths_for(sessions: set[str], report: Callable[[Path], None], checkpoint: Callable[[], None]) -> dict[str, set[Path]]:
    """Scan all accounts once. A failed directory read cannot prove absence."""
    roots, error = transcripts.discover_claude_config_dirs()
    if error:
        raise error
    found = {session: set[Path]() for session in sessions}
    for directory in {(root / "projects").resolve() for root in roots}:
        try:
            projects = list(directory.iterdir())
        except FileNotFoundError:
            continue
        except OSError:
            report(directory)
            raise
        for project in projects:
            checkpoint()
            try:
                mode = project.stat().st_mode
            except FileNotFoundError:
                report(project)
                continue
            except OSError:
                report(project)
                raise
            if not S_ISDIR(mode):
                continue
            for session in sessions:
                checkpoint()
                for suffix in (".jsonl", ".jsonl.zst"):
                    path = project / (session + suffix)
                    try:
                        _ = path.stat()
                    except FileNotFoundError:
                        continue
                    except OSError:
                        # Let the session scan retry this path or mark the session uncertain.
                        pass
                    found[session].add(path)
    return found


def scan(path: Path, receipts: list[send.RelayTranscriptReceipt],
         previous: CheckedTranscript | None, matches: set[str],
         checkpoint: Callable[[], None]) -> CheckedTranscript:
    """Read history backwards once. Resume at the first unchecked byte after an append."""
    with path.open("rb") as stream:
        status = os.fstat(stream.fileno())
        if previous and generation(status) == generation(previous.status) == generation(path.stat()):
            return previous
        head = stream.read(min(128, status.st_size))
        offset = 0
        if (previous and os.path.samestat(previous.status, status)
                and status.st_size > previous.status.st_size and previous.end and head.startswith(previous.head)):
            _ = stream.seek(previous.end - len(previous.boundary))
            if stream.read(len(previous.boundary)) == previous.boundary:
                offset = previous.end

        def appended() -> Iterator[tuple[int, bytes]]:
            _ = stream.seek(offset)
            while stream.tell() < status.st_size:
                start = stream.tell()
                parts: list[bytes] = []
                while stream.tell() < status.st_size:
                    checkpoint()
                    part = stream.readline(min(TRANSCRIPT_TAIL_CHUNK, status.st_size - stream.tell()))
                    if not part:
                        raise OSError("The transcript changed during the read.")
                    parts.append(part)
                    if part.endswith(b"\n"):
                        break
                yield start, b"".join(parts)

        candidates = [(datetime.fromisoformat(r.get("sent_at", "")), r) for r in receipts]
        oldest = min(at for at, _ in candidates)
        end = status.st_size
        for start, line in appended() if offset else reverse_transcript_lines(stream, raw=True, checkpoint=checkpoint):
            if not line.endswith(b"\n"):
                end = start
            record = worker_admission.transcript_record(line)
            if not isinstance(record, dict):
                continue
            stamp = record.get("timestamp")
            if not isinstance(stamp, str):
                continue
            try:
                at = datetime.fromisoformat(stamp)
            except ValueError:
                continue
            if not offset and at <= oldest:
                break
            body = send.relay_envelope_body(record)
            if body:
                digest = send.text_hash(body)
                for sent, receipt in candidates:
                    if at > sent and send.matches_relay_body(receipt, body, digest):
                        matches.add(receipt.get("delivery_id", ""))
        _ = stream.seek(max(0, end - 128))
        boundary = stream.read(min(128, end))
        if (generation(status) != generation(path.stat()) or len(boundary) != min(128, end)
                or len(head) != min(128, status.st_size)):
            raise OSError("The transcript changed during the read.")
        return CheckedTranscript(status, end, head, boundary)


@dataclass(frozen=True)
class WaitingNotice:
    mailbox: str
    digest: str
    receipts: list[send.RelayTranscriptReceipt]
    sessions: set[str]
    reason: str
    deadline: float


def candidates(keys: set[str], states: send.KeyStates, queue: dict[str, tuple[str, send.QueuedMessage]],
               limit: int) -> Iterator[tuple[tuple[str, str], WaitingNotice]]:
    for key in sorted(keys):
        state = states.get(key, {"last": {}})
        if state.get("pending") or state.get("batch_submission") or state.get("pause_acceptance"):
            continue
        notices = state.get("review_notices", {})
        for person in sorted(notices.keys() | state.get("missed_reviews", {}).keys()):
            notice = notices.get(person, "")
            attempt = states.get("kept-attempt:" + notice, {"last": {}})
            if attempt.get("pending") or state.get("delivery_copies", {}).get(person):
                continue
            receipts = state.get("review_receipts", {}).get(person, []).copy()
            receipts.extend(attempt.get("kept_receipts", []))
            missed = state.get("missed_reviews", {}).get(person)
            if missed:
                if missed.get("copies_exhausted") is not True or not missed.get("reason") or not missed.get("receipts"):
                    continue
                if notice in queue and send.active_kept(queue[notice][1]):
                    continue
                prior = missed.get("receipts", [])
                receipts.extend(prior)
                wait = WaitingNotice(missed["mailbox"], "", receipts, {r["session"] for r in prior},
                                     missed["reason"], float("inf"))
            elif notice in queue:
                mailbox, entry = queue[notice]
                stamp = entry["time"]
                digest = send.text_hash(entry["text"])
                copies = attempt.get("delivery_copies", {})
                if (entry["key"] != key or entry.get("review_recipient") != person
                        or not entry.get("kept_id") or not send.active_kept(entry)
                        or entry.get("review_batch")
                        or entry.get("peer_host") or entry.get("director_id")
                        or max(copies.values(), default=0) >= limit
                        or any(state["last"].get(slot) != stamp
                               or send.accepted_wait(state, slot, stamp) != send_result.HandoffWait.QUEUED
                               or state.get("handoffs", {})[slot].get("text_hash") != digest for slot in (person, mailbox))):
                    continue
                if "initial_receipt" in entry:
                    receipts.append(entry["initial_receipt"])
                sessions = {r["session"] for r in receipts}
                if receipts and copies.get(mailbox, 0) <= 0:
                    continue
                if not receipts:
                    if any(copies.values()) or entry.get("prior_copies"):
                        continue
                    session = (mailbox.removeprefix("session:") if mailbox.startswith("session:")
                               else entry.get("recipient_session"))
                    if not session:
                        continue
                    sessions.add(session)
                reason = send.review_delay(states, notice)
                deadline = float("inf") if reason else entry.get("kept_notice_at", 0)
                wait = WaitingNotice(mailbox, digest, receipts, sessions, reason, deadline)
            else:
                continue
            if all(r.get("delivery_id") and r.get("body_sha256") and r.get("sent_at")
                   and r["session"] and Path(r["session"]).name == r["session"] for r in receipts):
                yield (key, person), wait


@dataclass(frozen=True)
class MissingReceipt:
    keys: tuple[int, ...]
    proofs: list[send.RelayTranscriptReceipt]
    transcripts: dict[Path, tuple[int, ...]]


@dataclass
class FormerOwners:
    previous: dict[tuple[str, str], MissingReceipt] = field(default_factory=dict)
    checked: dict[tuple[str, str], MissingReceipt] = field(default_factory=dict)

    @cached_property
    def snapshot(self) -> tuple[int, ...]:
        parts: list[int] = []
        # An append changes only the second file. The file number keeps the two results apart.
        for number, name in enumerate(("keys.json", "keys.changes")):
            with suppress(FileNotFoundError):
                parts.extend((number, *generation((send.STATE / name).stat())))
        return tuple(parts)

    @cached_property
    def states(self) -> send.KeyStates:
        _ = self.snapshot
        return send.read_key_states(require_readable=True)

    def arrived(self, key: str, person: str) -> bool:
        pair = key, person
        prior = self.previous.get(pair)
        if prior and prior.keys == self.snapshot:
            proofs = prior.proofs
        else:
            proofs = send.saved_review_receipts(self.states, key, person)
        try:
            files = {path: generation(path.stat()) for session in {proof["session"] for proof in proofs}
                     for path in sessions.transcript_locations(session)}
        except OSError:
            return send.review_arrived(proofs)
        changed = not prior or prior.proofs != proofs or prior.transcripts != files
        if send.review_arrived(proofs, check_transcripts=changed):
            return True
        self.checked[pair] = MissingReceipt(self.snapshot, proofs, files)
        return False


@dataclass(frozen=True)
class TimerRound:
    requested: set[str]
    waits: dict[tuple[str, str], WaitingNotice]
    former: FormerOwners = field(default_factory=FormerOwners)

    def waiting(self, key: str, row: staff.StaffRow, text: str) -> WaitingNotice | None:
        if key.startswith(("review:", "list-follower:")):
            self.requested.add(key)
        wait = self.waits.get((key, row.id))
        if not wait:
            return None
        try:
            session = row.current_session
            host = staff.member_machine(row)
            if (not host or not staff.same_worktree_host(host, send.machine())
                    or not isinstance(row.paused, staff.Active) or not isinstance(row.exited, staff.Active)
                    or isinstance(row.resume_pending, staff.ResumePending)
                    or wait.mailbox not in (f"session:{session}", f"staff:{row.id}")
                    or session not in wait.sessions
                    or wait.digest and send.text_hash(text) != wait.digest):
                return None
            if any(batch.state_path.exists() for identity in (row.id, session)
                   for batch in review_hold.review_file_keys(identity)):
                return None
            # A send to the staff mailbox starts delivery at once when this marker exists.
            if wait.digest and wait.mailbox == f"staff:{row.id}" and review_hold.kept_marker(row.id).exists():
                return None
            for receipt in wait.receipts:
                if (send.STATE / "postmaster/results" / (receipt.get("delivery_id", "") + ".json")).exists():
                    return None
            if send.now().timestamp() < wait.deadline:
                return wait
        except (OSError, ValueError, RuntimeError, conf.Unusable):
            pass
        return None


class ReceiptReader:
    def __init__(self) -> None:
        self.lock: threading.Lock = threading.Lock()
        self.requested: set[str] = set()
        self.coverage: dict[str, list[send.RelayTranscriptReceipt]] = {}
        self.files: dict[Path, CheckedTranscript] = {}
        self.matches: set[str] = set()
        self.missing: dict[tuple[str, str], MissingReceipt] = {}
        self.reported: set[Path] = set()

    def report(self, path: Path) -> None:
        if path not in self.reported:
            self.reported.add(path)
            print(f"List receipt check could not use {path}", file=sys.stderr)

    def prepare(self, stopping: Callable[[], bool] = lambda: False) -> TimerRound:
        def checkpoint() -> None:
            if stopping():
                raise ScanStopped

        with self.lock:
            keys, self.requested = self.requested, set()
            former = FormerOwners(self.missing)
            self.missing = former.checked
            if not keys:
                self.coverage.clear()
                self.files.clear()
                self.matches.clear()
                return TimerRound(self.requested, {}, former)
            try:
                return self._prepare(keys, former, checkpoint)
            except ScanStopped:
                self.requested.update(keys)
                self.coverage.clear()
                self.files.clear()
                self.matches.clear()
                return TimerRound(self.requested, {}, former)
            except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError, conf.Unusable):
                self.files.clear()
                return TimerRound(self.requested, {}, former)

    def _prepare(self, keys: set[str], former: FormerOwners, checkpoint: Callable[[], None]) -> TimerRound:
        folder = send.STATE / "queue"
        states = former.states
        queue: dict[str, tuple[str, send.QueuedMessage]] = {}
        sources_by_notice: dict[str, Path] = {}
        damaged: set[Path] = set()
        duplicates: set[str] = set()
        for path in folder.iterdir() if folder.exists() else ():
            checkpoint()
            if path.suffix != ".jsonl":
                continue
            try:
                for mailbox, entry in send.waiting_queue_entries(path):
                    notice = entry.get("review_notice", "")
                    if notice in queue:
                        duplicates.add(notice)
                        self.report(sources_by_notice[notice])
                        self.report(path)
                    sources_by_notice[notice] = path
                    queue[notice] = mailbox, entry
            except (OSError, ValueError):
                damaged.add(path)
                self.report(path)
        waits: dict[tuple[str, str], WaitingNotice] = {}
        for pair, wait in candidates(keys, states, queue, send.delivery_copy_limit()):
            notice = states[pair[0]].get("review_notices", {}).get(pair[1], "")
            if notice in duplicates or sources_by_notice.get(notice) in damaged:
                continue
            mailbox = wait.mailbox
            path = send.queue_for(mailbox) if mailbox.startswith("session:") else send.queue_path(mailbox)
            if path not in damaged:
                waits[pair] = wait
        groups: dict[str, list[send.RelayTranscriptReceipt]] = {}
        for wait in waits.values():
            for receipt in wait.receipts:
                groups.setdefault(receipt["session"], []).append(receipt)
        paths = paths_for(set(groups), self.report, checkpoint) if groups else {}
        checked: dict[Path, CheckedTranscript] = {}
        uncertain: set[str] = set()
        self.matches.intersection_update(r.get("delivery_id", "") for wait in waits.values() for r in wait.receipts)
        for session, receipts in groups.items():
            previous = self.files if self.coverage.get(session) == receipts else {}
            sources = paths[session]
            if any(path.suffix == ".zst" for path in sources):
                uncertain.add(session)
                continue
            try:
                complete: dict[Path, CheckedTranscript] = {}
                for path in sources:
                    checkpoint()
                    complete[path] = scan(path, receipts, previous.get(path), self.matches, checkpoint)
            except (OSError, ValueError, RuntimeError, TypeError):
                uncertain.add(session)
                continue
            checked.update(complete)
        checkpoint()
        self.coverage = groups
        self.files = checked
        safe_waits = {key: wait for key, wait in waits.items()
                     if not any(r["session"] in uncertain or r.get("delivery_id", "") in self.matches
                                for r in wait.receipts)}
        return TimerRound(self.requested, safe_waits, former)
