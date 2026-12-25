#!/usr/bin/env python3
"""Send one message to a Claude session, a Codex worker, or the user: the one way scripts do it.

Agents holding the SendMessage tool call it directly; scripts call this. The rules
every message follows are /message (~/.claude/commands/message.md).

  send.py --to NAME|uds:<path>|session:<id>|worker:<unit>/<worker>|codex:<thread>
          [--from NAME] [--summary TEXT] [--key KEY [--repeat-minutes N | --once-per-key]]
          [--here | --machine HOST] [--timeout SECONDS]
          (--text TEXT | --file PATH | stdin)
  send.py --to user --text-id ID --value KEY=VALUE ... [--through-silence] [--user-asked]
                          a registered push; --help lists the templates
  send.py ack KEY       later sends with KEY are skipped
  send.py reopen KEY    forget KEY, including its review failure and repeat window
  send.py pending [NAME]  print and clear what is kept for this session, or for NAME's
  send.py received NAME HH:MM
                          print again a message that this session read, by its sender
                          and its Sent time
  send.py drain-sockets   deliver recent stuck socket replies; archive files at least 24 h old
  send.py deliver-kept STAFF_ID
                          send the messages kept after a busy conversation lock;
                          the lock holder starts it when it frees the lock
  send.py retire --to ADDRESS --from SENDER --key KEY
                          remove obsolete queued messages for ADDRESS; for --to user,
                          also stop the emergency push sent with KEY (see below)
  send.py clear-check     retire each live emergency push whose --clears-when check passes

Pane workers use worker:<unit>/<worker>.

Delivery. A Claude recipient is tried through the postmaster outbox first when
its heartbeat is fresh. A proved miss permits a headless `claude -p` relay.
Unconfirmed postmaster delivery starts no relay and creates no queued copy.
The relay can forward one SendMessage call. It runs sonnet in auto mode (haiku cannot run in auto mode),
with hooks, MCP and slash commands off and the caller's CLAUDE_* variables
removed, so it never passes for the session that ran this. Its relay
name is separate from the sender, who is named in the message. Delivery is read from the
SendMessage tool result in the relay's stream, never from what the model says.
Relays without the fallback token save the last stream in STATE/relay/<to>.jsonl.
Staff `worker:` paths deliver through observed panes or their holders.
Other `codex:` addresses use a reported herdr pane or the shared Codex daemon.
An absent staff recipient keeps its queue without selecting a session family.
One staff snapshot selects each staff recipient.
Unit names also accept the form from copies.unit_owner. Ambiguous staff names stop delivery.
Use a staff name or staff:<id> to reach the current staff conversation.
An explicit session or registered socket address keeps its native conversation.
A name without a staff row matches the registry name of a Claude producer, session, or freestanding agent.
An unmatched name is refused without a relay or queue.
Explicit non-staff addresses keep their transport and queue behavior.
Worker addresses use native IDs from the local or peer roster for staff lookup.
Each message records its runtime sender ID separately from `--from`.
Queues and SSH forwarding retain the original sender ID.
`--here` checks only this machine. `--machine` accepts a configured alias or host name and uses its SSH alias.

`--to user` requires a registered `--text-id`. The template supplies the title and action. `--need`
says what they must do: `note` nothing, `decision` decide while work goes on,
`blocked` act before work can go on, repeated until they acknowledge it. How
it reaches them is `user()`'s business: no caller names the channel.

`--key` names a message.
A retry with the same key, text and recipient returns SKIPPED while one saved copy waits.
With `--repeat-minutes`, a send with the same key to the
same recipient inside the window is skipped; `ack` skips every later send with
the key until `reopen`. A failed send does not count. A delivered send or a
message kept for later delivery holds the window, so a retry cannot deliver a
queued copy twice. During silence, a keyed push can replace a pending push from the same sender.
The key and the Question reference must match.
`--through-silence` sends a user push during silence. Review and priority stay the same.
`--user-asked` sends a requested `nate.adhoc` push as written. Silence rules still apply.
A normal push does not repeat or need acknowledgement.

One event sends one emergency push. An emergency push (`--to user --need blocked`)
with no `--key` gets the key `user-emergency:<sender>:<first 12 hex of the title's
sha256>`. With no `--repeat-minutes`, its window is the push's lifetime on the
phone, pushover.EXPIRE_S, counted from the last push that went out: a repeat is
skipped and its reason names the `send.py retire` that ends the first push.
`retire --to user` forgets the key's last send to the user, so the next send with
it goes out at once. Lower needs (note, decision) have a window only with
`--repeat-minutes`.

An emergency push stops by itself when its cause is fixed. `--clears-when CMD` gives a shell
command, run on this machine, that exits 0 when the cause is gone (`--clears-when github-warm-status`).
A sent push with it is recorded in STATE/emergencies.json: key, sender, check, machine (the host
that posted the push: this one, or --machine HOST), sent and expires (sent + pushover.EXPIRE_S).
`clear-check` runs each record's check with no stdin and a check_timeout() limit. On exit 0 it
retires the push as `retire --to user` does (on the posting host over ssh when that is another
host) and removes the record; it drops an expired record; it never pushes. It prints one line per
record: `retired: KEY from SENDER: ...`, `kept: KEY from SENDER: ...`, `dropped: KEY from SENDER: ...`,
or `FAILED: KEY from SENDER: ...` (the record stays; exit 3). With no records it prints nothing.
The notifier tick (notifier.sh) runs it on both machines when the file exists, and github-warmup
runs it after the keys are warm. An emergency push with neither `--clears-when` nor
`--self-clearing` is refused: REFUSED, exit 2. `--self-clearing` is for a script that retires its
own push (stall_watch.py, escalate.py); sessions that send by hand give `--clears-when`.

(user, 2026-10-05) Outcomes have a header followed by any payload lines and are logged with the full
message text as one JSON line in STATE/log.jsonl:
  SENT: how                                                       exit 0
  RETRY: why     keyed delivery in progress; retry later        exit 6
  SKIPPED: why   acknowledged, inside the repeat window, or       exit 0
                 an emergency push with the key is still live,
                 or a mac.locked push for a Mac with its switch enabled.mac off
  PENDING: why   an earlier send has not confirmed acceptance     exit 5
  QUEUED: why    a Claude recipient not reached; kept in          exit 1
                 STATE/queue/, the latest per key, under the
                 recipient's Claude session id, so a rename loses
                 nothing. A known staff member without live transport
                 keeps messages under its current session id.
  FAILED: why    delivery failed or remains unconfirmed           exit 3
                 A reader can still receive a copy.
  REPLACED: why  a newer version replaced this push; not sent     exit 0
  KEPT: why      saved for a batch, pause, retry or reader notice exit 0
                 This does not confirm delivery to the original recipient.
  REFUSED: why   rejected before delivery; not kept              exit 2
  HELD: not sent, failed review; revise and resend, no fallback     exit 4
        The detail gives the record command and the showrunner step for an
        auto-mode refusal, or the template for paid credit use.
        For a Go request, open the ask with the_list.py ask.
        Then send session.needs_go with the List item number.
  HELD: repeat guard: copy N held; owner notice queued             exit 4
        The same text went to the same receiver too often. The guard holds
        this copy and tells the owner. It is not a failed send: a caller that
        sends a notice goes on with its work.
`retire --to user` forgets the key's last send to the user and removes queued and kept copies without a Question reference.
It prints the counts, then the result of cancelling emergency repeats for KEY.
  cancelled: the emergency push for KEY stopped                 exit 0
  nothing to cancel: no emergency push for KEY is repeating      exit 0
  FAILED: the emergency push for KEY may still repeat: why       exit 3
Usage errors, an unreadable --file and an empty message exit 2. STATE is $XDG_STATE_HOME/message, or ~/.local/state/message.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import fcntl
import hashlib
import json
import math
import os
import errno
import re
import select
import selectors
import shlex
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections import Counter
from collections.abc import Callable, Container, Generator, Iterable, Mapping, MutableMapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager, nullcontext, suppress
from contextvars import ContextVar, copy_context
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from functools import cache, partial
from io import StringIO
from pathlib import Path
from stat import S_ISREG
from threading import Lock
from typing import TYPE_CHECKING, BinaryIO, Literal, NamedTuple, NoReturn, NotRequired, TextIO, TypeGuard, TypedDict, cast, get_args, overload

from scripts.accounts import claude_login
from scripts.alerts import registry, switch
from scripts.herdr.place import HerdrPlace
from scripts.agents import remote as machine_routes
from scripts.agents import worker_lifecycle
from scripts.herdr import herdr_types, message_proof as _message_proof
from scripts.lib import process_group, transcripts
from scripts.message.address import CODEX_PREFIX, SESSION_PREFIX, SOCKET_PREFIX, STAFF_PREFIX, USER as USER, WORKER_PREFIX
from scripts.production import session_staff, staff, unit_lookup, unit_names
from scripts.production.development_roles import base_kind, is_test_kind
from scripts.lib import agent_program, conf, copy_record, file_lock, machines, operation_deadline, peer_reach, process_start, session_folder
from scripts.lib.atomic_file import AtomicDurabilityUnconfirmed, AtomicPublicationFailed, prepared_replacement, sync_folder, write_bytes_atomic
from scripts.lib.atomic_file import write_text_atomic as write_atomic
from scripts.notify import decision_priority
from scripts.notify.push_catalog import NEEDS_GO_ASK, NEEDS_GO_TEXT
from scripts.message import review_hold, send_budget
from scripts.message.review_hold import (
    log_release_wait as log_release_wait, machine as machine, now as now, report_release_error as report_release_error,
    MESSAGE_LINE_BREAK, quote_sender_lines as quote_sender_lines, sent_line as sent_line,
)
from scripts.message.send_result import (
    HANDOFF_HEADER, HANDOFF_UNREAD, NOT_ARRIVED_HEADER, ONE_COPY_WAITS, REPEAT_GUARD_DETAIL, HandoffWait,
    Outcome as Outcome, EXIT as EXIT, OUTCOME_HEADERS as OUTCOME_HEADERS,
    OutcomeHeader as OutcomeHeader, NoOutcomeHeader as NoOutcomeHeader, parse_outcome as parse_outcome,
    ConfirmedSendOutcome as ConfirmedSendOutcome, UnconfirmedSendOutcome as UnconfirmedSendOutcome,
    send_outcome as send_outcome,
)
from scripts.message import sessions  # noqa: E402
from scripts.message.relay_identity import (
    RelayIdentity, SavedRelaySender, live_relay_identity, read_relay_sender, relay_reply_address, relay_session_name,
    remove_dead_identity,
)
from scripts.message import postmaster  # noqa: E402
from scripts.message import codex_daemon  # noqa: E402
if TYPE_CHECKING:
    from scripts.message import roster
    from scripts.accounts import accounts
    from scripts.whoami.account import named_account_environment
from scripts.notify import push_texts  # noqa: E402
from scripts.notify import push_reference
from scripts.notify import question_pushes
from scripts.whoami import mac_fallback_token
from scripts.message import rca  # noqa: E402
from scripts.message import repeat_guard  # noqa: E402
from scripts.notify import silence  # noqa: E402
from scripts.notify.push_reference import PushIdentity
from scripts.lib.user_zone import shown_time, user_zone  # noqa: E402
from scripts.lib.probe_session import PROBE_ENV  # noqa: E402
from scripts.notify.user_action import (FIX, REFUSED_BEFORE_SENDING, ActionRefused, ActionRequired, ActionUnstated,
                         UserAction, NoActionRequired, action_conflicts, named_places, notification_message,
                         parse_user_action, SessionLine, split_session, session_prefix, typed_texts)  # noqa: E402

STATE = review_hold.message_state_directory()
SESSIONS = Path.home() / ".claude" / "sessions"
USER_CHANNEL = Path(__file__).resolve().parent.parent / "notify" / "pushover.py"
# On the remote host: its own interpreter shim and copy of this script.
REMOTE = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/message/send.py"'
MODEL = "sonnet"
AUTO_MODE_TEXT = "auto_mode.refused"
AUTO_MODE_CALL = ('~/.claude/scripts/lib/py ~/.claude/scripts/message/send.py --to user --text-id auto_mode.refused'
                  + ' --value session=<session> --value machine=<machine>'
                  + ' --value "command=<a refused command>" [one --value command=... for each]'
                  + ' [--value "waits=<a short clause such as its build waits or its merge waits>"]'
                  + ' [--value "rule=<the allow rule>"]')
PAID_CREDITS_TEXT = "quota.paid_credits"
PAID_CREDITS_CALL = ('~/.claude/scripts/lib/py ~/.claude/scripts/message/send.py --to user --text-id quota.paid_credits'
                     + ' --value account=<account> --value machine=<machine> --value credits=<paid credits left>'
                     + ' --value "refill=<when its plan refills>" --value "next_reset=<the next Codex reset>"')
PAID_CREDITS_QUEUED_TEXT = "quota.paid_credits_queued"
PAID_CREDITS_QUEUED_CALL = ('~/.claude/scripts/lib/py ~/.claude/scripts/message/send.py --to user'
                            + ' --text-id quota.paid_credits_queued --value account=<account> --value machine=<machine>'
                            + ' --value credits=<paid credits left> --value "refill=<when its plan refills>"')
PAID_CREDITS_REPORT = re.compile(r"\bpaid[\s-]+credits?\b|\bcodex_credit_accounts\b", re.IGNORECASE)
PAID_CREDITS_HELD = ("not sent: this push reports paid credit use. Send it with the quota.paid_credits template: "
                     + PAID_CREDITS_CALL + ". When a workers move is queued, send quota.paid_credits_queued: "
                     + PAID_CREDITS_QUEUED_CALL)
# A Mac with its switch enabled.mac off is not locked: mac_test.machine_switched_off stops this push.
# A sent push also stops when the Mac switch goes off: see mac_locked_check.
MAC_LOCKED_TEXT = "mac.locked"
NEEDS_GO_CALL = ('~/.claude/scripts/lib/py ~/.claude/scripts/message/send.py --to user --text-id session.needs_go'
                 + ' --value "session=<session>" --value "item=<item number>"')
NEEDS_GO_REPORT = re.compile(r"\btype:?\s+[\"'`\u201c]?Go:|\buntil you (allow|type)\b|\bwaits? for your go\b"
                             + r"|\b(?:press|tap|click)\s+(?:the\s+)?go(?:\s+button)?\s+on\s+(?:(?:the|a)\s+)?list\b",
                             re.IGNORECASE)
NEEDS_GO_STEPS = ("Open the ask first with " + NEEDS_GO_ASK.format(item="<item number>")
                  + ". Then send the template with the item number. " + NEEDS_GO_CALL
                  + '. If the item has several Go boxes, add --value "ask=<ask id>".')
NEEDS_GO_HELD = "not sent: this push asks for a Go. " + NEEDS_GO_STEPS
# A refusal that stops work goes to the showrunner, which unblocks the unit; nate gets no push (List 5663).
REFUSAL_STOPS_WORK = ("If the refused step stops work, send the block to your showrunner with send.py --urgent. "
                      + "A refusal sends no push, and no session.needs_go.")
# Registered pushes a session or script sends with --text-id; `send.py --help` lists them.
SESSION_TEMPLATES = {
    "decision.choices": "a decision with structured choices and a recommendation; see review.py show decision.choices.",
    AUTO_MODE_TEXT: ("auto mode refused a command. send.py opens its root cause case and sends no push: "
                     + "a session that continues its work sends the user nothing. " + AUTO_MODE_CALL
                     + ". " + REFUSAL_STOPS_WORK),
    PAID_CREDITS_TEXT: ("an account now spends paid credits; a script with no Claude session names itself with --from. "
                        + PAID_CREDITS_CALL),
    PAID_CREDITS_QUEUED_TEXT: ("an account now spends paid credits and the user queued a workers move; workers wait for"
                               + " the move, never go to Claude. " + PAID_CREDITS_QUEUED_CALL),
    NEEDS_GO_TEXT: "a session waits for a Go on a List item. " + NEEDS_GO_STEPS,
    "nate.adhoc": "an update the user asked for with /nate adhoc; see /nate.",
}
AUTO_MODE_REPORT = re.compile(r"\bauto[\s-]mode\b", re.IGNORECASE)
AUTO_MODE_REFUSAL = re.compile(r"\b(refused|denied|stopped)\b", re.IGNORECASE)
AUTO_MODE_HELD = ("not sent: an auto-mode refusal sends no push. Record it with " + AUTO_MODE_CALL
                  + ". " + REFUSAL_STOPS_WORK)
# A refused command opens its root cause case and sends no push (List 659).
AUTO_MODE_RECORDED = "no push: the root cause case of the refused command is open. " + REFUSAL_STOPS_WORK
PERMISSION_MODE = "auto"
# Exec preserves this PID: Claude's cc-socks/<pid>.sock belongs to the recorded process.
# Publish before Claude starts, so even an immediate reply can resolve its sender.
RELAY_EXEC = """import os, sys
from pathlib import Path
from scripts.message.relay_identity import publish_relay_identity
publish_relay_identity(os.getpid(), sys.argv[2], Path(sys.argv[1]), sender_native_id=sys.argv[3])
os.execvpe(sys.argv[4], sys.argv[4:], os.environ)
"""
EMERGENCIES = "emergencies.json"
NO_CLEAR_STEP = ("an emergency push (--need blocked) repeats on the phone until it is cancelled, and this one has no"
                 + ' way to clear. Add --clears-when "<command that exits 0 when fixed>", such as'
                 + " --clears-when github-warm-status: send.py then cancels the push when that command exits 0")


def delivery_timeout() -> float:
    """Default delivery budget in seconds."""
    return conf.read("send").number("delivery_timeout")


def kill_grace() -> float:
    """Relay shutdown grace in seconds."""
    return conf.read("send").number("kill_grace")


def user_cancel_timeout() -> float:
    """Emergency cancellation budget in seconds."""
    return conf.read("send").number("user_cancel_timeout")


def check_timeout() -> float:
    """Emergency check budget in seconds."""
    return conf.read("send").number("check_timeout")


Need = Literal["note", "decision", "blocked"]
CHANNEL_PRIORITY: dict[Need, str] = {"note": "0", "decision": "0", "blocked": "2"}
_ACKNOWLEDGED_AT = " acknowledged at "


def acknowledged_skip_reason(key: str, at: str) -> str:
    """Name the acknowledgement that prevents a keyed send."""
    return f"key {key!r}{_ACKNOWLEDGED_AT}{at}; `send.py reopen` to resume"


def is_acknowledged_skip(reason: str) -> bool:
    """Distinguish an acknowledged skip from a repeat-window skip."""
    return _ACKNOWLEDGED_AT in reason


LogEntry = TypedDict("LogEntry", {"time": str, "machine": str, "from": str, "to": str, "key": str | None,
                                  "summary": str, "text": str, "outcome": Outcome | Literal["unconfirmed"], "detail": str,
                                  "kept_id": NotRequired[str], "kept_event": NotRequired[str],
                                  "via": NotRequired[Literal["postmaster", "relay", "queue"]],
                                  "postmaster": NotRequired[postmaster.PostmasterStatus],
                                  "seconds": NotRequired[float], "human": NotRequired[bool], "receiver": NotRequired[str],
                                  "sender_native_id": NotRequired[str], "review_ask": NotRequired[str]})


class RelayTextDifference(TypedDict):
    first_difference: int
    approved_window: str
    sent_window: str | None


class RelayMismatch(TypedDict):
    time: str
    to: str | None
    to_truncated: bool
    text_difference: NotRequired[RelayTextDifference]
    summary_changed: NotRequired[bool]


class SocketRecoveryAttempt(TypedDict):
    key: str
    time: str


class QueuedProcessGeneration(TypedDict):
    pid: int
    started: str
    socket: str


class QueuedClaudeMailbox(TypedDict):
    kind: Literal["conversation", "staff"]
    machine: str
    conversation: str
    staff_id: NotRequired[str]
    generation: NotRequired[QueuedProcessGeneration]


class SavedRelayProcess(TypedDict):
    kind: Literal["relay-process"]
    machine: str
    generation: QueuedProcessGeneration
    reply_to: NotRequired[QueuedClaudeMailbox]


class ArrivalSource(TypedDict):
    sender: str
    native: str
    owner: str
    receipt: str
    subject: str


class RelayTranscriptReceipt(TypedDict):
    offsets: NotRequired[dict[str, int]]
    wait_for_resume: NotRequired[bool]
    session: str
    text: str
    ambiguous: NotRequired[bool]
    delivery_id: NotRequired[str]
    claim_id: NotRequired[str]
    body_sha256: NotRequired[str]
    sent_at: NotRequired[str]


DirectorDelivery = Literal["worker-only", "pending", "confirmed"]
WorkerDelivery = Literal["unread", "consumed", "director-only"]
RESULT_HANDOFF = "kept-handoff:kept-attempt:"


class ResultContext(TypedDict):
    role: Literal["source", "handoff"]
    after_stop: bool


class OrdinaryMessage(Enum):
    ORDINARY = "ordinary"


DeliveryContext = ResultContext | OrdinaryMessage


def read_result_context(value: object) -> ResultContext:
    fields = as_dict(value)
    role = fields.get("role")
    after_stop = fields.get("after_stop")
    if role not in ("source", "handoff") or type(after_stop) is not bool:
        raise ValueError("A result needs a role and an explicit stop policy.")
    return ResultContext(role="source" if role == "source" else "handoff", after_stop=after_stop)


def stopped_result(context: DeliveryContext) -> bool:
    return isinstance(context, dict) and context["after_stop"]


KeyedMessage = TypedDict(
    "KeyedMessage",
    {
        "time": str,
        "turn_order": int,
        "result_context": NotRequired[ResultContext],
        "from": str,
        "to": str,
        "key": str,
        "summary": str,
        "text": str,
        "reason": str,
        "shown_sender": NotRequired[str],
        "sender_native_id": NotRequired[str],
        "arrival_warning": NotRequired[bool],
        "arrival_sources": NotRequired[list[ArrivalSource]],
        "sender_staff_id": NotRequired[staff.StaffId],
        "implicit_sender": NotRequired[bool],
        "review_batch": NotRequired[bool],
        "urgent": NotRequired[bool],
        "socket_recovery": NotRequired[str],
        "relay_started": NotRequired[str],
        "relay_sender": NotRequired[str],
        "socket_reply": NotRequired[bool],
        "stable_recipient": NotRequired[str],
        "claude_recipient": NotRequired[QueuedClaudeMailbox],
        "send_order": NotRequired[int],
        "once_per_key": NotRequired[bool],
        "review_recipient": NotRequired[str],
        "review_notice": NotRequired[str],
        "reference": NotRequired[push_reference.PushReference],
        "kept_after_busy": NotRequired[bool],
        "after_stop": NotRequired[bool],
        "delivered_unconfirmed": NotRequired[bool],
        "kept_receipt": NotRequired[str],
        "kept_id": NotRequired[str],
        "unread_header": NotRequired[str],
        "peer_host": NotRequired[str],
        "broadcast_notice": NotRequired[str],
        "notice_targets": NotRequired[str],
        "director_id": NotRequired[staff.StaffId],
        "recipient_session": NotRequired[str],
        "prior_copies": NotRequired[int],
        "kept_notice_at": NotRequired[float],
        "result_pass": NotRequired[str | Literal[False]],
        "result_escalated": NotRequired[bool],
        "result_director_accepted": NotRequired[bool],
        "tries_stopped": NotRequired[bool],
        "director_delivery": NotRequired[DirectorDelivery],
        "worker_delivery": NotRequired[WorkerDelivery],
        "result_origin": NotRequired[str],
        "director_proof": NotRequired[str],
        "director_heading": NotRequired[str],
        "duty_due": NotRequired[bool],
        "handoff_attempt": NotRequired[str],
        "handoff_history": NotRequired[list[str]],
        "resume_failure": NotRequired[str],
        "result_details": NotRequired[str],
        "run_stopped": NotRequired[bool],
        "initial_receipt": NotRequired[RelayTranscriptReceipt],
    },
)
UnkeyedMessage = TypedDict(
    "UnkeyedMessage",
    {
        "time": str,
        "turn_order": int,
        "result_context": NotRequired[ResultContext],
        "from": str,
        "to": str,
        "key": None,
        "summary": str,
        "text": str,
        "reason": str,
        "shown_sender": NotRequired[str],
        "sender_native_id": NotRequired[str],
        "arrival_warning": NotRequired[bool],
        "arrival_sources": NotRequired[list[ArrivalSource]],
        "sender_staff_id": NotRequired[staff.StaffId],
        "implicit_sender": NotRequired[bool],
        "review_batch": NotRequired[bool],
        "urgent": NotRequired[bool],
        "socket_recovery": NotRequired[str],
        "relay_started": NotRequired[str],
        "relay_sender": NotRequired[str],
        "socket_reply": NotRequired[bool],
        "stable_recipient": NotRequired[str],
        "claude_recipient": NotRequired[QueuedClaudeMailbox],
        "send_order": NotRequired[int],
        "once_per_key": NotRequired[bool],
        "review_recipient": NotRequired[str],
        "review_notice": NotRequired[str],
        "reference": NotRequired[push_reference.PushReference],
        "kept_after_busy": NotRequired[bool],
        "after_stop": NotRequired[bool],
        "delivered_unconfirmed": NotRequired[bool],
        "kept_receipt": NotRequired[str],
        "kept_id": NotRequired[str],
        "unread_header": NotRequired[str],
        "peer_host": NotRequired[str],
        "broadcast_notice": NotRequired[str],
        "notice_targets": NotRequired[str],
        "director_id": NotRequired[staff.StaffId],
        "recipient_session": NotRequired[str],
        "prior_copies": NotRequired[int],
        "kept_notice_at": NotRequired[float],
        "result_pass": NotRequired[str | Literal[False]],
        "result_escalated": NotRequired[bool],
        "result_director_accepted": NotRequired[bool],
        "tries_stopped": NotRequired[bool],
        "director_delivery": NotRequired[DirectorDelivery],
        "worker_delivery": NotRequired[WorkerDelivery],
        "result_origin": NotRequired[str],
        "director_proof": NotRequired[str],
        "director_heading": NotRequired[str],
        "duty_due": NotRequired[bool],
        "handoff_attempt": NotRequired[str],
        "handoff_history": NotRequired[list[str]],
        "resume_failure": NotRequired[str],
        "result_details": NotRequired[str],
        "run_stopped": NotRequired[bool],
        "initial_receipt": NotRequired[RelayTranscriptReceipt],
    },
)


QueuedMessage = KeyedMessage | UnkeyedMessage


def required_kept_id(entry: QueuedMessage) -> str:
    if "kept_id" not in entry:
        raise KeyError("kept_id")
    return entry["kept_id"]


def required_result_context(entry: QueuedMessage) -> ResultContext:
    if "result_context" not in entry:
        raise KeyError("result_context")
    return entry["result_context"]


def result_director_accepted(entry: QueuedMessage) -> bool:
    if "result_director_accepted" not in entry:
        raise KeyError("result_director_accepted")
    return entry["result_director_accepted"]


class PostmasterOwner(TypedDict):
    entry_id: str
    owner_pid: int
    owner_start: str


class ReservedPostmaster(PostmasterOwner):
    stage: Literal["reserved"]


class PublishingPostmaster(PostmasterOwner):
    stage: Literal["publishing"]


class DirectRelayInProgress(PostmasterOwner):
    stage: Literal["direct-relay"]


class DirectRelayReady(PostmasterOwner):
    """The relay has not started the recipient write."""

    stage: Literal["direct-relay-ready"]


class RelayRetryBlocked(PostmasterOwner):
    """The postmaster allowed fallback. Older direct relays also used this stage."""

    stage: Literal["relaying"]


class RelayTranscriptCursor(TypedDict):
    file: str
    offset: int
    done: NotRequired[Literal[True]]


class NoRelayTranscriptReceipt(Enum):
    UNAVAILABLE = "this relay has no transcript receipt"


class RelayAcceptanceUnconfirmed(PostmasterOwner):
    """The relay returned without proof of acceptance or non-delivery."""

    stage: Literal["relay-unconfirmed"]
    transcript_receipt: NotRequired[RelayTranscriptReceipt]
    transcript_offsets: NotRequired[dict[str, RelayTranscriptCursor]]


class ResolvedPostmaster(PostmasterOwner):
    stage: Literal["resolved"]
    outcome: Literal["delivered", "queued", "failed", "expired", "withdrawn"]


PostmasterReservation = (
    ReservedPostmaster | PublishingPostmaster | DirectRelayInProgress | DirectRelayReady | RelayRetryBlocked
    | RelayAcceptanceUnconfirmed | ResolvedPostmaster
)


class PreparedBatchSubmission(TypedDict):
    stage: Literal["prepared"]
    entry_id: NotRequired[str]


class SubmittingBatch(TypedDict):
    stage: Literal["submitting"]
    owner_pid: int
    owner_start: str


BatchSubmission = PreparedBatchSubmission | SubmittingBatch


class PendingDelivery(TypedDict):
    text_hash: NotRequired[str]
    started: str
    limit_seconds: float
    relay_tries: NotRequired[int]
    relay_failed: NotRequired[Literal[True]]
    accepted_before: NotRequired[str]
    owner_pid: NotRequired[int]
    owner_start: NotRequired[str]
    clearing: NotRequired[Emergency]
    recipient: NotRequired[QueuedClaudeMailbox | SavedRelayProcess]
    postmaster: NotRequired[PostmasterReservation]
    codex_pane_unconfirmed: NotRequired[Literal[True]]
    codex_pane_expires_at: NotRequired[str | None]
    codex_pane_logical_recipient: NotRequired[str]
    once_per_key: NotRequired[bool]


class OnceRemoteDestination(TypedDict):
    host: str
    recipient: str


class LegacyQuestionSend(TypedDict):
    source: str
    reference: push_reference.QuestionReference


class CodexBatchQueueTarget(TypedDict):
    thread: str
    message_id: str
    text: str
    socket: NotRequired[str]
    arrival: NotRequired[codex_daemon.SavedArrival]


class CodexBatchPaneTarget(TypedDict):
    thread: str
    text: str


class CodexBatchReceiptTarget(TypedDict, total=False):
    codex_batch_queue: CodexBatchQueueTarget
    codex_batch_pane: CodexBatchPaneTarget


class LegacyWorkerPaneTarget(TypedDict):
    worker: str
    session: str


class KeyHandoff(TypedDict):
    resume_key: NotRequired[str]
    text_hash: NotRequired[str]
    accepted_at: str
    wait: HandoffWait


class DirectorRetry(TypedDict):
    earlier: NotRequired[list[RelayTranscriptReceipt]]
    submitted: NotRequired[bool]
    receipt: RelayTranscriptReceipt
    retry_at: float


class PeerAcceptance(TypedDict):
    arrival: codex_daemon.SavedArrival


class MissedReview(TypedDict):
    reason: str
    copies_exhausted: NotRequired[bool]
    receipts: NotRequired[list[RelayTranscriptReceipt]]
    queued_at: str
    mailbox: str


class KeyState(CodexBatchReceiptTarget):
    missed_reviews: NotRequired[dict[str, MissedReview]]
    review_notices: NotRequired[dict[str, str]]
    review_receipts: NotRequired[dict[str, list[RelayTranscriptReceipt]]]
    # Map each pane worker to the copies that each session got. A worker receipt does not hold the session.
    worker_sessions: NotRequired[dict[str, dict[str, int]]]
    # Map each recipient to its claim time. A failed send releases its claim.
    last: dict[str, str]
    pause_acceptance: NotRequired[dict[str, str]]
    handoffs: NotRequired[dict[str, KeyHandoff]]
    pending: NotRequired[dict[str, str | PendingDelivery]]
    acknowledged: NotRequired[str]
    clearing: NotRequired[Emergency]
    clearings: NotRequired[dict[str, Emergency]]
    once_confirmed: NotRequired[bool]
    once_accepted: NotRequired[bool]
    delay_notice_attempted: NotRequired[bool]
    once_remote: NotRequired[OnceRemoteDestination]
    once_remote_notified: NotRequired[bool]
    once_delivery_interrupted: NotRequired[bool]
    director_retry: NotRequired[DirectorRetry]
    paused_batches: NotRequired[list[str]]
    paused_receipts: NotRequired[dict[str, str]]
    director_proof: NotRequired[str]
    delivery_copies: NotRequired[dict[str, int]]
    producer_receipts: NotRequired[list[RelayTranscriptReceipt]]
    kept_receipts: NotRequired[list[RelayTranscriptReceipt]]
    kept_notice_at: NotRequired[float]
    notice_failures: NotRequired[int]
    # The reader of a notice received the text. A queue, a pause file and a manual retirement do not set this mark.
    notice_delivered: NotRequired[Literal[True]]
    absence_evidence: NotRequired[str]
    absence_start: NotRequired[float]
    absence_last: NotRequired[float]
    absence_checks: NotRequired[int]
    socket_failures: NotRequired[int]
    peer_results: NotRequired[dict[str, Literal["accepted", "limit"] | PeerAcceptance]]
    arrival: NotRequired[codex_daemon.SavedArrival]
    director_relay_expired: NotRequired[Literal[True]]
    user_question: NotRequired[LegacyQuestionSend]
    legacy_worker_pane: NotRequired[LegacyWorkerPaneTarget]
    batch_submission: NotRequired[BatchSubmission]


KeyStates = MutableMapping[str, KeyState]


@dataclass(frozen=True)
class ClaudeSender:
    session_id: str


@dataclass(frozen=True)
class CodexSender:
    thread_id: str


@dataclass(frozen=True)
class UnavailableSender:
    """The message has no recorded runtime identity."""


SenderStamp = ClaudeSender | CodexSender | UnavailableSender


@dataclass(frozen=True)
class RuntimeSender:
    """Use the same native identity for routing and failure handling."""

    stamp: SenderStamp | None = None


@dataclass(frozen=True)
class BatchSender:
    """Use the process identity only to select the relay account."""


@dataclass(frozen=True)
class NoStaffSender:
    """No staff row identifies the sender."""


@dataclass(frozen=True)
class ForwardedSender:
    stamp: SenderStamp
    relay_staff: staff.StaffId | NoStaffSender = NoStaffSender()


@dataclass(frozen=True)
class QueueOrder:
    """Order one send before its delivery can finish."""
    value: int


def new_queue_order() -> QueueOrder:
    """Issue a shared sequence number under the queue lock."""
    with locked():
        return next_queue_order_locked()


def next_queue_order_locked() -> QueueOrder:
    path = STATE / "queue-order"
    try:
        previous = int(path.read_text(encoding="utf-8"))
        if previous < 0:
            raise ValueError("negative queue order")
    except (OSError, ValueError):
        previous = 0
        for queue in (STATE / "queue").glob("*.jsonl"):
            try:
                entries = read_queue(queue)
            except (OSError, UnicodeError):
                continue
            previous = max(previous, max((max(entry["turn_order"], entry.get("send_order", 0)) for entry in entries), default=0))
        for claim in (STATE / "kept-claims").glob("*.json"):
            for key, value in as_dict(loads(claim.read_text(encoding="utf-8"))).items():
                if key.startswith("turn:"):
                    previous = max(previous, claimed_turn(value))
    order = QueueOrder(previous + 1)
    write_atomic(path, str(order.value) + "\n")
    return order


@dataclass(frozen=True)
class LegacyQueueOrder:
    """Keep the queue rules for a caller without an attempt order."""


LEGACY_QUEUE_ORDER = LegacyQueueOrder()


@dataclass(frozen=True)
class ConversationRecipient:
    machine: str
    conversation: str

    @property
    def address(self) -> str:
        return f"session:{self.conversation}"


@dataclass(frozen=True)
class StaffClaudeRecipient:
    staff_id: staff.StaffId
    current: ConversationRecipient


ClaudeMailbox = ConversationRecipient | StaffClaudeRecipient


@dataclass(frozen=True)
class NoRelayReplyMailbox:
    """The relay has no known conversation for recovery."""


NO_RELAY_REPLY_MAILBOX = NoRelayReplyMailbox()


@dataclass(frozen=True)
class RelayProcessRecipient:
    machine: str
    pid: int
    started: str
    reply_to: ConversationRecipient | NoRelayReplyMailbox = NO_RELAY_REPLY_MAILBOX


ClaudeRecipientIdentity = ConversationRecipient | RelayProcessRecipient | StaffClaudeRecipient


class UnqualifiedStaffLookup(Enum):
    LEGACY = "use the existing staff route"


@dataclass(frozen=True)
class FixedStaffLookup:
    to: staff.StaffId
    kind: staff.Kind
    owner: staff.StaffOwner | UnqualifiedStaffLookup = UnqualifiedStaffLookup.LEGACY

    @classmethod
    def for_member(cls, row: staff.StaffRow, membership: staff.StaffSnapshot) -> FixedStaffLookup:
        if is_test_kind(row.kind):
            owner = staff.resolve_owner(membership, row.id)
            if isinstance(owner, (staff.OwnerFenced, staff.OwnerStopped)):
                owner = owner.owner
            if isinstance(owner, staff.StaffOwner):
                return cls(row.id, row.kind, owner)
        return cls(row.id, row.kind)

    def member(self, membership: staff.StaffSnapshot) -> staff.StaffRow | RecipientLookupFailed:
        if isinstance(self.owner, staff.StaffOwner):
            try:
                staff.require_current_owner(self.owner)
            except (OSError, staff.StaffRefused) as error:
                return RecipientLookupFailed(str(error))
            return self.owner.row
        for row in staff.active(membership, self.kind):
            if row.id == self.to and not row.awaits_legacy_removal:
                return row
        return RecipientLookupFailed(f"staff ID {self.to} has no current {self.kind} row")


@dataclass(frozen=True)
class NoFixedStaffLookup:
    """Allow delivery without a fixed staff requirement."""


NO_FIXED_STAFF_LOOKUP = NoFixedStaffLookup()


@dataclass(frozen=True)
class RetiredDirector:
    staff_id: staff.StaffId


DirectorRelayOwner = FixedStaffLookup | RetiredDirector | review_hold.NoDirectorBatchOwner


@dataclass(frozen=True)
class DirectorGroupRelay:
    generation: review_hold.DirectorBatchGeneration
    owner: DirectorRelayOwner


@dataclass(frozen=True)
class NoPaneReportCheck:
    """The relay does not use the missing argv fallback."""


@dataclass(frozen=True)
class ClaudeDeliveryAttempt:
    recipient: ClaudeRecipientIdentity
    pid: int
    started: str
    socket: str
    staff_requirement: FixedStaffLookup | NoFixedStaffLookup = NO_FIXED_STAFF_LOOKUP
    fallback_pane: HerdrPlace | NoPaneReportCheck = NoPaneReportCheck()
    director_group: DirectorGroupRelay | Literal[False] = False


@dataclass(frozen=True)
class NoClaudeDeliveryAttempt:
    """This message has no bound Unix socket delivery."""


def conversation_recipient(mailbox: ClaudeMailbox) -> ConversationRecipient:
    return mailbox.current if isinstance(mailbox, StaffClaudeRecipient) else mailbox


def _claude_recipient_key(recipient: ClaudeRecipientIdentity) -> str:
    if isinstance(recipient, StaffClaudeRecipient):
        return staff_queue_key(recipient.staff_id)
    if isinstance(recipient, RelayProcessRecipient):
        return f"relay-process:{recipient.machine}:{recipient.pid}:{recipient.started}"
    return recipient.address if recipient.machine == machine() else f"{recipient.machine}/{recipient.address}"


def stable_mailbox_key(mailbox: ClaudeMailbox) -> str:
    return staff_queue_key(mailbox.staff_id) if isinstance(mailbox, StaffClaudeRecipient) else mailbox.address


def _mailbox_record(mailbox: ClaudeMailbox) -> QueuedClaudeMailbox:
    target = conversation_recipient(mailbox)
    if isinstance(mailbox, StaffClaudeRecipient):
        return QueuedClaudeMailbox(kind="staff", machine=target.machine, conversation=target.conversation,
                                   staff_id=str(mailbox.staff_id))
    return QueuedClaudeMailbox(kind="conversation", machine=target.machine, conversation=target.conversation)


def _generation_record(attempt: ClaudeDeliveryAttempt) -> QueuedProcessGeneration:
    return QueuedProcessGeneration(pid=attempt.pid, started=attempt.started, socket=attempt.socket)


def _attempt_record(attempt: ClaudeDeliveryAttempt) -> QueuedClaudeMailbox | SavedRelayProcess:
    generation = _generation_record(attempt)
    recipient = attempt.recipient
    if isinstance(recipient, RelayProcessRecipient):
        saved = SavedRelayProcess(kind="relay-process", machine=recipient.machine, generation=generation)
        if not isinstance(recipient.reply_to, NoRelayReplyMailbox):
            saved["reply_to"] = _mailbox_record(recipient.reply_to)
        return saved
    mailbox = _mailbox_record(recipient)
    mailbox["generation"] = generation
    return mailbox


@dataclass(frozen=True)
class DirectRelayClaim:
    key: str
    recipient: str
    entry_id: str


@dataclass(frozen=True)
class NoDirectRelayClaim:
    """This message does not own a keyed direct relay."""


@dataclass(frozen=True)
class OrdinarySendAcceptance:
    """Use the ordinary send outcome and exception behavior."""

    def start(self) -> None:
        """Leave acceptance tracking inactive."""


@dataclass
class MovePromptAcceptance:
    """Track whether a move needs proof before it can save a queue copy."""

    may_have_started: bool = False

    def start(self) -> None:
        self.may_have_started = True


class DeliveryReservationLost(RuntimeError):
    """The staff reservation no longer permits the transport to start."""


@dataclass
class StaffTransportAcceptance:
    reservation: staff.DeliveryReservation
    previous: SendAcceptance
    started: bool = False
    proof: staff.DeliveryProof | Literal["unproved"] = "unproved"

    def start(self) -> None:
        if not self.started:
            if not staff.start_delivery(self.reservation, retention=staff.DeliveryStartRetention.KEEP_UNPROVED):
                raise DeliveryReservationLost(f"delivery {self.reservation.delivery_id!r} lost its reservation")
            self.started = True
        self.previous.start()

    def save_proof(self, proof: staff.DeliveryProof) -> None:
        if self.started:
            try:
                if staff.mark_delivery_proof(self.reservation, proof):
                    self.proof = proof
            except (OSError, staff.StaffRefused):
                # The started reservation still prevents another transport attempt.
                pass


SendAcceptance = OrdinarySendAcceptance | MovePromptAcceptance | StaffTransportAcceptance
ORDINARY_SEND_ACCEPTANCE = OrdinarySendAcceptance()


def _save_transport_proof(acceptance: SendAcceptance, proof: staff.DeliveryProof) -> None:
    if isinstance(acceptance, StaffTransportAcceptance):
        acceptance.save_proof(proof)


@dataclass(frozen=True)
class Message:
    """Routing identity and body with sending-machine display text, or the raw sender for legacy callers."""
    to: str
    sender: str
    summary: str
    text: str
    key: str | None
    shown_sender: str = ""
    human: bool = False
    stamp: SenderStamp = UnavailableSender()
    claude_attempt: ClaudeDeliveryAttempt | NoClaudeDeliveryAttempt = field(
        default=NoClaudeDeliveryAttempt(), compare=False, repr=False)
    review_delivery: bool = False
    sent_header: str = field(default_factory=lambda: sent_line(now()), compare=False, repr=False)
    review_batch: bool = False
    urgent: bool = False
    once_per_key: bool = False
    producer_repeat_aliases: tuple[str, ...] = field(default=(), compare=False, repr=False)
    staff_session_aliases: tuple[str, ...] = field(default=(), compare=False, repr=False)
    direct_relay_claim: DirectRelayClaim | NoDirectRelayClaim = field(
        default_factory=NoDirectRelayClaim, compare=False, repr=False)
    message_kind: review_hold.SessionMessageKind = review_hold.SessionMessageKind.ORDINARY
    acceptance: SendAcceptance = field(default=OrdinarySendAcceptance(), compare=False, repr=False)
    review_ask: str = ""
    review_queue_recipient: str = ""
    relay_membership: staff.StaffSnapshot | None = field(default=None, compare=False, repr=False)
    relay_sender_stamp: SenderStamp | None = field(default=None, compare=False, repr=False)
    arrival_sources: tuple[review_hold.ReviewMessage, ...] = ()
    kept_batch_text: bool = False
    socket_reply: bool = field(default=False, compare=False, repr=False)
    implicit_sender: bool = False
    delivery_id: str = field(default="", compare=False)
    result_context: DeliveryContext = OrdinaryMessage.ORDINARY

    def __post_init__(self) -> None:
        if not self.shown_sender:
            object.__setattr__(self, "shown_sender", self.sender)

    @property
    def has_batch_text(self) -> bool:
        """Keep the generated sender lines in new and replayed batches."""
        return self.review_batch or self.kept_batch_text


@dataclass(frozen=True)
class SenderNotResolved:
    pass


@dataclass(frozen=True)
class ShownSender:
    text: str


@dataclass(frozen=True)
class NoHeldRevision:
    pass


@dataclass(frozen=True)
class HeldRevision:
    source: str
    identity: str
    machine: str = ""


RevisionHold = NoHeldRevision | HeldRevision
NO_HELD_REVISION = NoHeldRevision()


@dataclass(frozen=True)
class FailedPush:
    title: str
    action: UserAction
    body: str
    hold: RevisionHold = NO_HELD_REVISION
    reviewed: bool = False
    need: Need = "note"
    held: bool = False
    text_id: str = ""
    sender: str = ""

    @property
    def fallback_allowed(self) -> bool:
        return (self.reviewed and not self.held and self.need == "blocked"
                and any(entry.id == self.text_id for entry in push_texts.catalog()))

    @property
    def message(self) -> str:
        session, body = split_session(self.body)
        return notification_message(self.action, body, session)

    @property
    def text(self) -> str:
        return (f"Title: {self.title}\n{self.message}\n\n"
                + f"Sent by: {self.sender} · Template: {self.text_id}")


@dataclass(frozen=True)
class NoFailedPush:
    pass


FailureText = FailedPush | NoFailedPush
NO_FAILED_PUSH = NoFailedPush()


class ReviewedPushRecord(TypedDict):
    title: str
    action: str | None
    body: str
    held: NotRequired[bool]
    held_source: NotRequired[str]
    held_identity: NotRequired[str]
    held_machine: NotRequired[str]
    text_id: NotRequired[str]
    sender: NotRequired[str]


class FailedPushRecord(ReviewedPushRecord):
    time: float
    message: str
    fallback: str
    reviewed: bool
    need: Need


class FailedPushTransportRecord(ReviewedPushRecord):
    reviewed: bool
    need: Need


UNREVIEWED_FALLBACK = ("Only a reviewed blocked push with a registered template can use a fallback. "
    "Use send.py with a registered template after you repair the delivery failure.")


HELD_FALLBACK = "This push was not sent because it failed review. Revise it and resend it with send.py; no fallback is allowed."


def failure_detail(reason: str, failed: FailedPush) -> str:
    if failed.held:
        return reason.partition(" fallback text:")[0] + " " + HELD_FALLBACK
    reason = reason.partition(" fallback text:")[0].partition(" " + UNREVIEWED_FALLBACK)[0]
    return reason + (" fallback text:\n" + failed.text if failed.fallback_allowed else " " + UNREVIEWED_FALLBACK)


class Result(NamedTuple):
    outcome: Outcome
    detail: str
    failure: FailureText = NO_FAILED_PUSH
    receiver: str = ""
    arrival: codex_daemon.Arrival = codex_daemon.ClientPresence.UNCHECKED
    not_arrived: str = ""

    @property
    def arrival_warning(self) -> str:
        return self.arrival.warning if isinstance(self.arrival, codex_daemon.UnknownClient) else ""


class PauseHandoff(Result):
    """The pause hold has the message."""

    wait: HandoffWait = HandoffWait.RESUME


class BatchHandoff(Result):
    """The batch has the message."""

    wait: HandoffWait = HandoffWait.BATCH


class QueuedHandoff(Result):
    """The queue has the message."""

    wait: HandoffWait = HandoffWait.QUEUED


class MoveRelayQueued(QueuedHandoff):
    """The move caller can stop. The queue must check the relay receipt."""


class RepeatGuardHeld(Result):
    """The repeat guard took responsibility for the owner notice."""


REPEAT_GUARD_REPORT = "SEND_HOLD: repeat-guard"


class PaneTextDelivered(Result):
    """The observed worker pane accepted the text input."""


class WorkerMessageUnconfirmed(Result):
    """The ordinary message may have reached the worker pane."""


class ConfirmedKeptDelivery(Result):
    """A receipt proves that the recipient has the message of an earlier try."""


class RecordedDeliveryAcceptance(Result):
    """This keyed send has durable acceptance; later bookkeeping must not repeat it."""


class RecordedQueuedHandoff(RecordedDeliveryAcceptance, QueuedHandoff):
    """The queue has the message and the key records the handoff."""


class RelayTransportFailure(Result):
    """The relay could not complete the transport."""


class ExhaustedRelayDelivery(RelayTransportFailure):
    """The recipient queue can accept the message after the last receipt check."""


class RecipientNotReached(Result):
    """The send attempt transmitted no message bytes to the recipient."""


class UnverifiedRecipient(RecipientNotReached):
    """The socket owner check failed. Only a reader can receive the message."""


class UnknownPeerRecipient(RecipientNotReached):
    """The peer could not select a unique recipient before submission."""


class RelayNotStarted(RecipientNotReached, RelayTransportFailure):
    """The transport failed before the first byte reached the receiver."""


class ReplacementPlanFailed(RecipientNotReached):
    """The first socket missed and the next owner check failed."""


class ConfirmedSocketMiss(RecipientNotReached):
    """No message bytes reached the selected socket."""


class DirectorGenerationUnavailable(RecipientNotReached):
    """The timer cannot deliver to the process that received the group."""


class DirectorBatchUndeliverable(Result):
    """The group has no safe recipient."""


class KeptLookupMiss(Result):
    """The roster cannot confirm a native address."""


class KeptRecipientOffline(Result):
    """The new route has no live recipient."""


class DeliveryLimitReached(Result):
    """The sender submitted the last permitted copy."""


class DirectorBatchLockBusy(Result):
    """The saved group needs another release attempt."""


class DirectorReceiptBusy(review_hold.MessageStateBusy):
    """The relay accepted the group before the message lock became busy."""

    def __init__(self, key: str, message: Message, error: review_hold.MessageStateBusy) -> None:
        super().__init__(str(error))
        self.key: str = key
        self.message: Message = message


class BatchMessageStateBusy(DirectorBatchLockBusy):
    """The worker can retry after it takes the shared message lock."""


class RepeatedReleaseBusy(DirectorBatchLockBusy):
    """The repeats ended with a busy lock. The last report of the late messages is complete."""


def busy_release(error: review_hold.DirectorReleaseLockBusy) -> DirectorBatchLockBusy:
    if isinstance(error, review_hold.MessageStateBusy):
        return BatchMessageStateBusy("kept", str(error))
    return DirectorBatchLockBusy("kept", str(error))


class DirectorBatchQueueUnreadable(OSError):
    """A queue that can hold the group receipt is unreadable."""


class DirectorFallbackUnconfirmed(Exception):
    """The group contains a fallback copy with no confirmed outcome."""


class UnconfirmedPush(Result):
    """A remote push can arrive after the sender loses the SSH response."""


class UncertainRelayDelivery(Result):
    """Keep the relay claim and report an unconfirmed review delivery."""


class UnconfirmedPostmasterDelivery(UncertainRelayDelivery):
    """The postmaster owns delivery; retain the key and do not send again."""


class UnconfirmedRepeatDelivery(UnconfirmedPostmasterDelivery):
    """A repeat found no receipt for the previous attempt."""


class UncertainBatchDelivery(Result):
    """The sender stopped during submission. Keep the batch for audit."""


class ProducerRelayPending(Result):
    """Keep the group until the relay receipt resolves."""


class ProducerReceiptIncomplete(ProducerRelayPending):
    """A scan ended without proof. No new copy can go yet."""


class ProducerRelayStalled(ProducerRelayPending):
    """The receipt check found no match. The group still waits for a retry."""


class ProducerCopiesExhausted(ProducerRelayPending):
    """The final complete scan found no receipt."""


class CodexBatchPending(Result):
    """Keep the group reserved while Codex acceptance is uncertain."""


POSTMASTER_UNCONFIRMED = "postmaster delivery is unconfirmed; the message may already have arrived; do not resend it by hand"
DIRECTOR_COPY_UNKNOWN = "The arrival of the director copy stayed unknown."
BATCH_SUBMISSION_UNCONFIRMED = "the batch may already have arrived"


@dataclass(frozen=True)
class NoClaudeRoute:
    pass


@dataclass(frozen=True)
class PendingPostmasterClaim:
    entry_id: str
    session: sessions.SessionRecord


@dataclass(frozen=True)
class ClaudeRoute:
    via: Literal["postmaster", "relay", "queue"]
    postmaster: postmaster.PostmasterStatus
    seconds: float
    claim: PendingPostmasterClaim | None = None


Route = NoClaudeRoute | ClaudeRoute
NO_CLAUDE_ROUTE = NoClaudeRoute()


class RelayAttempt(NamedTuple):
    message: Message


@dataclass(frozen=True)
class NoQueuedProcessGeneration:
    """No Claude process generation was proved for this mailbox."""


NO_QUEUED_PROCESS_GENERATION = NoQueuedProcessGeneration()


class SessionIdWithoutLiveRecipient(NamedTuple):
    recipient: ClaudeMailbox
    generation: session_staff.ProvedProcessGeneration | NoQueuedProcessGeneration = NO_QUEUED_PROCESS_GENERATION
    socket_fault: str = ""

    @property
    def address(self) -> str:
        return conversation_recipient(self.recipient).address


class ClaudeRoutingFailed(NamedTuple):
    failure: unit_lookup.SocketUnavailable


RelayPlan = RelayAttempt | SessionIdWithoutLiveRecipient | ClaudeRoutingFailed


@dataclass(frozen=True)
class NoUserRecipient:
    pass


MessageUserAction = UserAction | NoUserRecipient


@dataclass(frozen=True)
class ClaudeRecipient:
    address: str


@dataclass(frozen=True)
class CodexSessionRecipient:
    address: str
    thread_id: str
    name: str
    daemon: codex_daemon.CodexDaemon


@dataclass(frozen=True)
class CodexPaneRecipient:
    address: str
    place: HerdrPlace
    thread_id: str

    @property
    def claim_recipient(self) -> StableRecipient:
        return StableRecipient(f"codex:{self.thread_id}")


@dataclass(frozen=True)
class QueuedStaffRecipient:
    address: str
    name: str
    session_id: str
    incomplete_name_lookup: bool = False


@dataclass(frozen=True)
class PaneWorkerRecipient:
    row: staff.StaffRow


SessionRecipient = ClaudeRecipient | CodexSessionRecipient | CodexPaneRecipient


@dataclass(frozen=True)
class UserDelivery:
    """Deliver through the user-notification gate."""


@dataclass(frozen=True)
class RemoteDelivery:
    host: str
    address: str
    selected_conversation: bool = False


@dataclass(frozen=True)
class RecipientClosed:
    """The sender found a closed or stopped Codex worker with no route."""
    address: str

    def as_result(self) -> Result:
        return Result("closed", f"{self.address} has a closed or stopped worker pane")


@dataclass(frozen=True)
class RecipientAbsent:
    """The roster search proved that the Codex thread has no match."""
    address: str

    def as_result(self) -> Result:
        return Result("absent", f"no live Codex session has address {self.address}")


@dataclass(frozen=True)
class RecipientLookupFailed:
    reason: str
    temporary: bool = field(default=False, compare=False)


class CodexClientAbsent(RecipientLookupFailed):
    """The daemon still lists the thread after its client exits."""


class AmbiguousStaffName(RecipientLookupFailed):
    """The sender must select a staff row."""


class RecipientResolutionFailed(SystemExit):
    """Recipient resolution stopped before any transport."""

    def __init__(self, reason: str) -> None:
        super().__init__(2)
        self.reason: str = reason


class RecipientNameMissing(RecipientResolutionFailed):
    """The recipient name has no staff row or live session."""


class RecipientNameAmbiguous(RecipientResolutionFailed):
    """Only the sender can select the recipient."""


class RecipientStaffLookupFailed(RecipientResolutionFailed):
    """The staff snapshot was unreadable before routing."""


@dataclass(frozen=True)
class NoStaffRecipient:
    """The target keeps its transport resolution because no staff row matches."""


_relay_sender_staff: ContextVar[staff.StaffId | NoStaffSender] = ContextVar(
    "relay_sender_staff", default=NoStaffSender())


@contextmanager
def relay_from_staff(identity: staff.StaffId | NoStaffSender) -> Generator[None]:
    """Use the saved staff ID to select the relay account."""
    token = _relay_sender_staff.set(identity)
    try:
        yield
    finally:
        _relay_sender_staff.reset(token)


@dataclass(frozen=True)
class StableRecipient:
    """Identify the recipient across changes to its transport address."""

    value: str


@dataclass(frozen=True)
class TransportQueueOwner:
    """Only the transport address identifies the queue owner."""


TRANSPORT_QUEUE_OWNER = TransportQueueOwner()


DeliveryRoute = SessionRecipient | QueuedStaffRecipient | PaneWorkerRecipient | UserDelivery | RemoteDelivery | RecipientClosed | RecipientAbsent | RecipientLookupFailed


@dataclass(frozen=True)
class LocalOnly:
    """Resolve and deliver only here."""


@dataclass(frozen=True)
class LocalThenPeer:
    """Ask the peer only after proving this machine has no match."""


@dataclass(frozen=True)
class NamedMachine:
    host: str


RecipientResolutionScope = LocalOnly | LocalThenPeer | NamedMachine


@dataclass(frozen=True)
class RecipientMatches:
    entries: list[roster.RosterEntry]
    destination: LocalOnly | NamedMachine
    problems: list[str]


@dataclass(frozen=True)
class LocalRosterIncomplete:
    problems: list[str]


@dataclass(frozen=True)
class RecipientSearchFailed:
    reason: str
    problems: list[str]


@dataclass(frozen=True)
class RosterLookup:
    to: str


@dataclass(frozen=True)
class ForwardedConversation:
    to: str


@dataclass(frozen=True)
class WorkerHolderRecipient:
    """Keep the holder from the worker's staff snapshot."""

    to: str
    staff_id: staff.StaffId


RecipientSelection = RosterLookup | ForwardedConversation | WorkerHolderRecipient | FixedStaffLookup


@dataclass(frozen=True)
class ExpectedStaffSession:
    session_id: str


@dataclass(frozen=True)
class VerifiedStaffDestination:
    address: str


@dataclass(frozen=True)
class TransportRecipientIdentity:
    """Keep the established per-address key identity."""


@dataclass(frozen=True)
class LogicalRecipientIdentity:
    """A stable recipient whose transport address may change."""
    name: str


@dataclass(frozen=True)
class LegacyReviewDelivery:
    batch: review_hold.ReservedMessageBatch
    key: review_hold.BatchRecipientKey


class Options(NamedTuple):
    selection: RecipientSelection
    sender: str | None
    summary: str | None
    key: str | None
    repeat_minutes: float | None
    scope: RecipientResolutionScope
    timeout: float
    need: Need
    action: MessageUserAction
    text: str | None
    file: str | None
    answerable: bool = False
    text_id: str = ""
    values: tuple[str, ...] = ()
    # The auto_mode.refused commands as given: rca.py opens its case with them.
    commands: tuple[str, ...] = ()
    # An emergency push's shell check that exits 0 when its cause is gone; "" for none.
    clears_when: str = ""
    # The sending script retires its own emergency push.
    self_clearing: bool = False
    shown_sender: ShownSender | SenderNotResolved = SenderNotResolved()
    human: bool = False
    no_accounting: bool = False
    report_recipient: bool = False
    sender_origin: RuntimeSender | ForwardedSender | BatchSender = RuntimeSender()
    due: str = ""
    reference: push_reference.PushReference = push_reference.NO_REFERENCE

    recipient_identity: TransportRecipientIdentity | LogicalRecipientIdentity = TransportRecipientIdentity()
    silence_policy: silence.SilencePolicy = silence.SilencePolicy.KEEP_DURING_SILENCE
    review_delivery: bool = False
    retry_words: bool = False
    urgent: bool = False
    skip_closed: bool = False
    user_asked: bool = False
    once_per_key: bool = False
    producer_release: review_hold.ReservedMessageBatch | LegacyReviewDelivery | review_hold.NoReservedMessageBatch = review_hold.NoReservedMessageBatch.EMPTY
    message_kind: review_hold.SessionMessageKind = review_hold.SessionMessageKind.ORDINARY
    director_release: DirectorGroupRelay | Literal[False] = False
    acceptance: SendAcceptance = OrdinarySendAcceptance()
    review_ask: str = ""
    owner_generation: int = 0
    delivery_id: str = ""
    broadcast_retry: bool = False
    broadcast_notice: str = ""
    kept_batch_text: bool = False
    socket_reply: bool = False
    kept_entry: QueuedMessage | None = None
    forwarded_kept: bool = False
    kept_handoff: bool = False
    result_context: DeliveryContext = OrdinaryMessage.ORDINARY
    peer_receipt: str = ""
    prior_copies: int = 0
    receipt_deadline: float = math.inf
    failure_log: list[tuple[Message, datetime, Route, str]] | None = None

    @property
    def retains_body(self) -> bool:
        return (self.kept_entry is not None or self.kept_handoff or self.forwarded_kept or bool(self.director_release)
                or not isinstance(self.producer_release, review_hold.NoReservedMessageBatch))

    @property
    def to(self) -> str:
        return self.selection.to


# ---------------------------------------------------------------------------
# State: one lock guards the key states and the queues. It is never held across
# a delivery, so a slow relay blocks nobody.
# ---------------------------------------------------------------------------


def file_name(name: str) -> str:
    return "".join(char if char.isalnum() or char in "._- " else "_" for char in name) or "_"


def loads(text: str) -> object:
    """json.loads as an `object`, so callers narrow before use."""
    try:
        return json.loads(text)  # pyright: ignore[reportAny]
    except ValueError:
        return None


def as_dict(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def as_list(value: object) -> list[object]:
    return cast("list[object]", value) if isinstance(value, list) else []


def as_str(value: object) -> str:
    return value if isinstance(value, str) else ""


def locked() -> AbstractContextManager[None]:
    return review_hold.lock_message_state(STATE)


_notice_keys: ContextVar[Path | None] = ContextVar("notice_keys", default=None)


def write_key_states(states: KeyStates) -> None:
    """Save and sync the key changes before the next external step."""
    review_hold.write_message_keys(_notice_keys.get() or STATE,
                                   states.records if isinstance(states, review_hold.KeyChanges) else states)


def read_key_states(*, require_readable: bool = False) -> KeyStates:
    return cast(KeyStates, review_hold.read_message_keys(_notice_keys.get() or STATE, require_readable=require_readable,
                                                         state=STATE))


@contextmanager
def key_states(*, require_readable: bool = False) -> Generator[KeyStates]:
    """Save the key file only if a record changed under the lock."""
    with locked():
        states = review_hold.KeyChanges(read_key_states(require_readable=require_readable))
        yield states
        if states.changed():
            write_key_states(states.records)


def queue_path(key: str) -> Path:
    return STATE / "queue" / f"{file_name(key)}.jsonl"


def session_key(session: sessions.SessionRecord) -> str:
    return f"session-{session['sessionId']}"


def staff_queue_key(identity: staff.StaffId) -> str:
    """Keep a member's queue key fixed across names and current sessions."""
    return f"staff:{identity}"


def queue_for(to: str, *, membership: staff.StaffSnapshot | None = None) -> Path:
    """Use a staff ID for names and a native key for explicit addresses."""
    if to.startswith("session:") and len(to) > len("session:"):
        return queue_path(f"session-{to.removeprefix('session:')}")
    if to.startswith("codex:") and len(to) > len("codex:"):
        return queue_path(to)
    if to.startswith("uds:"):
        session = sessions.addressed(to, sessions.live_sessions())
        if session is None:
            raise ValueError(dead_socket_reason(to))
        return queue_path(session_key(session))
    member = sessions.staff_recipient(to, staff.snapshot() if membership is None else membership)
    if isinstance(member, sessions.StaffNameMissing):
        raise ValueError(f"no staff row for {to!r}")
    return queue_path(staff_queue_key(member.id))


def _valid_queued_mailbox(value: object) -> bool:
    mailbox = as_dict(value)
    kind = mailbox.get("kind")
    if (kind not in ("conversation", "staff")
            or not all(as_str(mailbox.get(key)) for key in ("machine", "conversation"))
            or kind == "staff" and not as_str(mailbox.get("staff_id"))):
        return False
    if "generation" not in mailbox:
        return True
    generation = as_dict(mailbox["generation"])
    pid = generation.get("pid")
    return (isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
            and bool(as_str(generation.get("started"))) and isinstance(generation.get("socket"), str))


def _queued_message(value: object) -> QueuedMessage | None:
    values = as_dict(value)
    protected = "run_result_v1" in values
    if protected:
        if len(values) != 1:
            return None
        values = as_dict(values["run_result_v1"])
        try:
            context = read_result_context(values.get("result_context"))
        except ValueError:
            return None
        if ((context["role"] == "source") != (values.get("reason") == RUN_RESULT)
                or values.get("after_stop", context["after_stop"]) != context["after_stop"]):
            return None
        values["after_stop"] = context["after_stop"]
        if (values.get("director_delivery") not in ("worker-only", "pending", "confirmed")
                or values.get("worker_delivery") not in ("unread", "consumed", "director-only")
                or not as_str(values.get("kept_id"))):
            return None
        history = values.get("handoff_history", [])
        if not all(isinstance(item, str) for item in as_list(history)) or not isinstance(history, list):
            return None
    return decode_message_fields(values, protected=protected)


def decode_message_fields(value: object, *, protected: bool = False) -> QueuedMessage | None:
    values = as_dict(value)
    if not protected and "receipt_message" in values:
        values = as_dict(values["receipt_message"])
        if "initial_receipt" not in values:
            return None
    ticket = values.get("turn_order")
    if type(ticket) is not int or ticket < 0:
        values["turn_order"] = 0
    if not protected:
        _ = values.pop("result_context", None)
    if not protected and (values.get("reason") == RUN_RESULT or result_transport_key(as_str(values.get("key")), as_str(values.get("text")))):
        if "stopped before this result was ready." in as_str(values.get("text")).partition("\n")[0]:
            values["after_stop"] = True
        # Old senders also called queue admission acceptance.
        if "result_director_accepted" in values:
            values["result_director_accepted"] = False
        for field in ("director_delivery", "director_proof", "worker_delivery"):
            _ = values.pop(field, None)
    string_fields = ("time", "from", "to", "summary", "text", "reason")
    if not all(isinstance(values.get(field), str) for field in string_fields):
        return None
    key = values.get("key")
    if values.get("result_pass") == "":
        values["result_pass"] = False
    if "result_pass" in values and values["result_pass"] is not False and not isinstance(values["result_pass"], str):
        return None
    if "shown_sender" in values and not isinstance(values["shown_sender"], str):
        return None
    if any(field in values and not isinstance(values[field], str)
           for field in ("stable_recipient", "review_recipient", "review_notice", "resume_failure", "result_details", "result_origin",
                         "director_proof", "director_heading", "handoff_attempt")):
        return None
    if "claude_recipient" in values and not _valid_queued_mailbox(values["claude_recipient"]):
        return None
    order = values.get("send_order")
    if "send_order" in values and (not isinstance(order, int) or isinstance(order, bool) or order < 0):
        return None
    flags = ("arrival_warning", "review_batch", "urgent", "once_per_key", "delivered_unconfirmed", "implicit_sender",
             "after_stop", "result_escalated", "result_director_accepted", "tries_stopped", "duty_due", "run_stopped")
    if any(field in values and not isinstance(values[field], bool) for field in flags):
        return None
    if "arrival_sources" in values:
        sources = values["arrival_sources"]
        if not isinstance(sources, list) or any(
                not isinstance(as_dict(source).get(name), str) for source in cast(list[object], sources)
                for name in ("sender", "native", "owner", "receipt", "subject")):
            return None
    if "sender_native_id" in values:
        try:
            _ = read_sender_stamp(values["sender_native_id"])
        except ValueError:
            return None
    if any(field in values and not as_str(values[field]) for field in ("sender_staff_id", "director_id", "recipient_session", "kept_id", "unread_header", "kept_receipt", "peer_host", "broadcast_notice", "notice_targets")):
        return None
    if "initial_receipt" in values:
        receipt = as_dict(values["initial_receipt"])
        if (not all(isinstance(receipt.get(field), str) for field in ("session", "text", "sent_at", "body_sha256"))
                or not isinstance(receipt.get("wait_for_resume", False), bool)
                or not isinstance(receipt.get("delivery_id", ""), str)
                or not isinstance(receipt.get("offsets", {}), dict)
                or any(type(size) is not int or size < 0 for size in as_dict(receipt.get("offsets", {})).values())):
            return None
    if "kept_notice_at" in values:
        deadline = values["kept_notice_at"]
        if not isinstance(deadline, (float, int)) or isinstance(deadline, bool) or not math.isfinite(deadline):
            return None
    if "reference" in values:
        try:
            values["reference"] = push_reference.read_reference(values["reference"])
        except ValueError:
            return None
    if key is None:
        values["key"] = None
        return cast(UnkeyedMessage, cast(object, values))
    if isinstance(key, str):
        return cast(KeyedMessage, cast(object, values))
    return None


@dataclass(frozen=True)
class ReadableQueueRow:
    message: QueuedMessage
    raw: bytes


@dataclass(frozen=True)
class QueueRowNeedsInspection:
    raw: bytes


QueueRow = ReadableQueueRow | QueueRowNeedsInspection


def _read_queue_rows(path: Path, *, claims_needed: bool = True) -> list[QueueRow]:
    try:
        text = path.read_text(encoding="utf-8", newline="")
    except FileNotFoundError:
        return []
    rows: list[QueueRow] = []
    occurrences: Counter[bytes] = Counter()
    claims: dict[str, dict[str, str]] = {}
    with StringIO(text, newline="\n") as queue:
        for line in queue:
            raw = line.encode("utf-8")
            entry = _queued_message(loads(line))
            if claims_needed and entry is not None and (entry.get("kept_after_busy") or result_message(entry)):
                # Old rows have no ID. Distinguish equal rows without a queue rewrite.
                row_id = entry.get("kept_id")
                if not row_id:
                    occurrences[raw] += 1
                    prefix = f"{path.name}:{occurrences[raw]}:".encode()
                    row_id = hashlib.sha256(prefix + raw).hexdigest()
                    entry["kept_id"] = row_id
                owner = entry.get("stable_recipient", "")
                if owner not in claims:
                    claims[owner] = kept_claim(owner)
                receipt = claims[owner].get(row_id)
                if receipt:
                    entry["kept_receipt"] = receipt
            rows.append(QueueRowNeedsInspection(raw) if entry is None else ReadableQueueRow(entry, raw))
    return rows


def waiting_queue_entries(path: Path) -> Iterable[tuple[str, QueuedMessage]]:
    for row in _read_queue_rows(path, claims_needed=False):
        if not isinstance(row, ReadableQueueRow):
            raise ValueError("Unreadable queue row")
        if row.message.get("review_notice"):
            yield _saved_mailbox_key(row.message), row.message


def read_queue(path: Path) -> list[QueuedMessage]:
    return [row.message for row in _read_queue_rows(path) if isinstance(row, ReadableQueueRow)]


def _new_queue_row(entry: QueuedMessage) -> ReadableQueueRow:
    # Older workers preserve unknown rows. They cannot confirm a director handoff as delivery.
    if result_message(entry):
        if "kept_id" not in entry:
            entry["kept_id"] = uuid.uuid4().hex
        prepare_result(entry)
        return ReadableQueueRow(entry, (json.dumps({"run_result_v1": entry}) + "\n").encode("utf-8"))
    saved = {"receipt_message": entry} if "initial_receipt" in entry else entry
    return ReadableQueueRow(entry, (json.dumps(saved) + "\n").encode("utf-8"))


def _insert_queue_entry(rows: list[QueueRow], entry: QueuedMessage) -> None:
    # Reader-only messages keep the ticket from the original send across retries.
    # Messages that compete for transport need a new ticket at admission.
    if "send_order" in entry and not entry.get("kept_after_busy") and not result_message(entry):
        entry["turn_order"] = entry["send_order"]
    else:
        entry["turn_order"] = next_queue_order_locked().value
    insertion = len(rows)
    while insertion and isinstance(rows[insertion - 1], QueueRowNeedsInspection):
        insertion -= 1
    if insertion == len(rows) and rows and not rows[-1].raw.endswith(b"\n"):
        insertion -= 1
    rows.insert(insertion, _new_queue_row(entry))


def _matches_queued_key(entry: QueuedMessage, key: str,
                        recipient: StableRecipient | TransportQueueOwner, *, own_path: bool,
                        push: PushIdentity | None = None) -> bool:
    if entry["key"] != key or result_message(entry):
        return False
    identity = queued_push_identity(entry)
    if (identity.question is not None or push is not None) and identity != push:
        return False
    if "claude_recipient" in entry or "stable_recipient" in entry:
        owner = _saved_mailbox_key(entry)
        return isinstance(recipient, StableRecipient) and owner == recipient.value
    if isinstance(recipient, StableRecipient) and entry["to"].startswith(("session:", "staff:")):
        return own_path and entry["to"] == recipient.value
    return own_path


def queued_push_identity(entry: QueuedMessage) -> PushIdentity:
    return PushIdentity(entry["from"], entry["key"] or "", entry.get("reference", push_reference.NO_REFERENCE))


def _queued_not_newer(entry: QueuedMessage, order: QueueOrder | LegacyQueueOrder) -> bool:
    """Keep legacy handling when either side has no attempt order."""
    return isinstance(order, LegacyQueueOrder) or "send_order" not in entry or entry["send_order"] <= order.value


def _has_message_key(entry: QueuedMessage) -> TypeGuard[KeyedMessage]:
    return entry["key"] is not None


def _queue_entry(message: Message, reason: str, at: datetime) -> QueuedMessage:
    if message.key is None:
        entry: QueuedMessage = {
            "time": at.isoformat(),
            "turn_order": 0,
            "to": message.to,
            "key": None,
            "summary": message.summary,
            "text": message.text,
            "reason": reason,
            "shown_sender": message.shown_sender,
            "sender_native_id": sender_native_id(message.stamp),
            "from": message.sender,
        }
    else:
        entry = {
            "time": at.isoformat(),
            "turn_order": 0,
            "to": message.to,
            "key": message.key,
            "summary": message.summary,
            "text": message.text,
            "reason": reason,
            "shown_sender": message.shown_sender,
            "sender_native_id": sender_native_id(message.stamp),
            "from": message.sender,
        }
    if isinstance(message.result_context, dict):
        entry["result_context"] = message.result_context
        entry["after_stop"] = message.result_context["after_stop"]
    if message.message_kind is review_hold.SessionMessageKind.ARRIVAL_WARNING:
        entry["arrival_warning"] = True
    if message.arrival_sources:
        entry["arrival_sources"] = batch_sources(message.arrival_sources)
    if message.has_batch_text:
        entry["review_batch"] = True
    if message.socket_reply:
        entry["socket_reply"] = True
    return entry


def _notice_windows(at: datetime) -> KeyStates | None:
    """Read only the active notice windows under the queue lock."""
    limits = repeat_guard.configuration()
    if not isinstance(limits, repeat_guard.Limits):
        return None
    try:
        states = read_key_states(require_readable=True)
        windows = states.setdefault("failure-windows", {"last": {}})
        cutoff = (at - timedelta(seconds=limits.window_seconds)).isoformat()
        windows["last"] = {key: start for key, start in windows["last"].items() if start > cutoff}
        return states
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        print(f"send.py: cannot read notice windows: {error}", file=sys.stderr)
        return None


class ResultWithoutLink(Enum):
    OUTSIDE_PASS = "The run has no pass."
    UNKNOWN = "The pass could not be identified."


@dataclass(frozen=True)
class LinkedResultPass:
    instance: str

    def __post_init__(self) -> None:
        if not self.instance:
            raise ValueError("A linked result needs a pass ID.")


def enqueue(message: Message, reason: str, at: datetime, *,
            recipient: StableRecipient | TransportQueueOwner = TRANSPORT_QUEUE_OWNER,
            order: QueueOrder | LegacyQueueOrder = LEGACY_QUEUE_ORDER,
            membership: staff.StaffSnapshot | None = None,
            mailbox: ClaudeMailbox | NoRelayReplyMailbox = NO_RELAY_REPLY_MAILBOX,
            generation: session_staff.ProvedProcessGeneration | NoQueuedProcessGeneration = NO_QUEUED_PROCESS_GENERATION,
            director_group: bool = False,
            result_run: str = "",
            result_pass: LinkedResultPass | ResultWithoutLink = ResultWithoutLink.OUTSIDE_PASS,
            result_details: str = "",
            run_stopped: bool = False,
            kept_after_busy: bool = False,
            after_stop: bool = False,
            attempted: bool = False,
            initial_receipt: RelayTranscriptReceipt | None = None,
            retry_after_failure: bool = False,
            broadcast_notice: str = "",
            notice_targets: str = "",
            peer_host: str = "",
            ) -> None:
    """Keep an undelivered message under its selected mailbox."""
    if peer_host:
        assert isinstance(recipient, StableRecipient)
        path = queue_path(recipient.value)
    elif (message.key and message.key.startswith(("missing-recipient:", "detached-run:", RESULT_HANDOFF)) and kept_after_busy
          and isinstance(recipient, StableRecipient) and recipient.value.startswith(STAFF_PREFIX)):
        path = queue_path(recipient.value)
        if message.key.startswith(RESULT_HANDOFF):
            message = replace(message, to=recipient.value)
    elif isinstance(mailbox, NoRelayReplyMailbox):
        path = queue_for(message.to, membership=membership)
        if isinstance(recipient, StableRecipient) and recipient.value.startswith("staff:"):
            message = replace(message, to=recipient.value)
    else:
        owner = stable_mailbox_key(mailbox)
        path = queue_path(owner if isinstance(mailbox, StaffClaudeRecipient) else f"session-{mailbox.conversation}")
        message = replace(message, to=owner)
        recipient = StableRecipient(owner)
    entry = _queue_entry(message, reason, at)
    if kept_after_busy:
        if membership is None:
            membership = staff.snapshot()
        if message.implicit_sender:
            entry["implicit_sender"] = True
        reader = queued_reader(entry, membership)
        if reader.startswith(STAFF_PREFIX):
            entry["sender_staff_id"] = staff.StaffId(reader.removeprefix(STAFF_PREFIX))
    else:
        sender = _relay_sender_row(message.stamp, membership)
        if isinstance(sender, staff.StaffRow):
            entry["sender_staff_id"] = sender.id
    if isinstance(recipient, StableRecipient):
        entry["stable_recipient"] = recipient.value
    if not isinstance(mailbox, NoRelayReplyMailbox):
        saved = _mailbox_record(mailbox)
        attempt = message.claude_attempt
        if isinstance(attempt, ClaudeDeliveryAttempt) and not isinstance(attempt.recipient, RelayProcessRecipient):
            saved["generation"] = _generation_record(attempt)
        elif isinstance(generation, session_staff.ProvedProcessGeneration):
            saved["generation"] = QueuedProcessGeneration(pid=generation.pid, started=generation.started, socket="")
        entry["claude_recipient"] = saved
    if isinstance(order, QueueOrder):
        entry["send_order"] = order.value
    if message.key and message.review_queue_recipient:
        entry["review_recipient"] = message.review_queue_recipient
    if message.urgent:
        entry["urgent"] = True
    if kept_after_busy:
        entry["kept_after_busy"] = True
        if after_stop:
            entry["after_stop"] = True
        if message.to.startswith((STAFF_PREFIX, SESSION_PREFIX, CODEX_PREFIX)):
            members = membership if membership is not None else staff.snapshot()
            native = message.to.partition(":")[2]
            target = (members.by_id(staff.StaffId(native)) if message.to.startswith(STAFF_PREFIX)
                      else members.by_current_session(native))
            if target is not None and target.current_session:
                entry["recipient_session"] = str(target.current_session)
            if (target is not None and base_kind(target.kind) in ("worker", "unit")
                    and isinstance(target.parent, staff.ReportsTo)):
                entry["director_id"] = target.parent.id
        if reason == RUN_RESULT:
            if result_run:
                entry["result_origin"] = result_run
            resolve_result_owner(entry)
        if result_transport(entry) and attempted:
            entry["duty_due"] = True
        entry["kept_id"] = uuid.uuid4().hex
        if result_details:
            entry["result_details"] = result_details
        if run_stopped:
            entry["run_stopped"] = True
        if isinstance(result_pass, LinkedResultPass):
            entry["result_pass"] = result_pass.instance
        elif result_pass is ResultWithoutLink.UNKNOWN:
            entry["result_pass"] = False
        if initial_receipt is not None:
            entry["initial_receipt"] = initial_receipt
        if peer_host:
            assert isinstance(recipient, StableRecipient)
            entry["peer_host"] = peer_host
            entry["kept_id"] = recipient.value.removeprefix("peer:")
        if notice_targets:
            entry["notice_targets"] = notice_targets
        if broadcast_notice:
            entry["broadcast_notice"] = broadcast_notice
        entry["kept_notice_at"] = at.timestamp() + conf.read("send").number("session_batch_minutes") * 60
    if message.once_per_key and message.key is not None:
        assert entry["key"] is not None
        entry["once_per_key"] = True
    with locked():
        if isinstance(message, StoppedResultNotice) and not message.still_due_locked():
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        windowed = False
        window_states: KeyStates | None = None
        if message.once_per_key and message.key and message.key.startswith(("missing-recipient:", "detached-run:")):
            windowed = kept_after_busy and message.key.startswith("missing-recipient:") and message.key.endswith(":window")
            if windowed:
                window_states = _notice_windows(at)
                if window_states is not None:
                    windows = window_states["failure-windows"]["last"]
                    if message.key in windows:
                        return
                    windows[message.key] = at.isoformat()
                # Each window has its own retry budget. The queue remains durable without the index.
                assert "kept_id" in entry
                suffix = ":recovery:" if window_states is None else ":"
                notice_key = message.key + suffix + entry["kept_id"]
                message = replace(message, key=notice_key)
                assert _has_message_key(entry)
                entry["key"] = notice_key
            elif _once_accepted_locked(message.key):
                return
        queues = [(path, _read_queue_rows(path))]
        if result_message(entry) and any(isinstance(row, ReadableQueueRow) and row.message["key"] == entry["key"]
                                         and row.message["to"] == entry["to"] for row in queues[0][1]):
            return
        if message.key is not None and isinstance(recipient, StableRecipient) and not director_group:
            for previous in path.parent.glob("*.jsonl"):
                if previous == path:
                    continue
                try:
                    queues.append((previous, _read_queue_rows(previous)))
                except (OSError, UnicodeError):
                    continue
        if message.key is not None and any(
            isinstance(old, ReadableQueueRow)
            and _matches_queued_key(old.message, message.key, recipient, own_path=previous == path)
            and not _queued_not_newer(old.message, order)
            for previous, entries in queues for old in entries
        ):
            return
        kept = [old for old in queues[0][1] if message.key is None
                or isinstance(old, QueueRowNeedsInspection)
                or not _matches_queued_key(old.message, message.key, recipient, own_path=True)
                or arrival_unsaved_locked(old.message)]
        if message.review_delivery and message.key and kept_after_busy and not message.once_per_key:
            # A replacement keeps the deadline and copy count of the same notice.
            address = entry.setdefault("review_recipient", _saved_mailbox_key(entry))
            try:
                states = read_key_states(require_readable=True)
            except (OSError, ValueError):
                pass
            else:
                notices = states.setdefault(message.key, {"last": {}}).setdefault("review_notices", {})
                assert "kept_id" in entry
                entry["review_notice"] = notices.setdefault(address, entry["kept_id"])
                for _, rows in queues:
                    for old in rows:
                        if (isinstance(old, ReadableQueueRow) and old.message.get("review_notice") == entry["review_notice"]
                                and "kept_notice_at" in old.message):
                            entry["kept_notice_at"] = old.message["kept_notice_at"]
                if "kept_notice_at" in entry:
                    attempt = states.setdefault(kept_attempt_key(entry), {"last": {}})
                    entry["kept_notice_at"] = attempt.setdefault("kept_notice_at", entry["kept_notice_at"])
                write_key_states(states)
        # An identical keyed retry keeps its place in the queue.
        if (not kept_after_busy and len(kept) + 1 == len(queues[0][1])
                and any(isinstance(old, ReadableQueueRow)
                        and old.message == {**entry, "turn_order": old.message["turn_order"]}
                        for old in queues[0][1])):
            kept = queues[0][1]
        else:
            _insert_queue_entry(kept, entry)
        socket_failure = bounded_socket_fault(reason)
        if (attempted or socket_failure) and kept_after_busy:
            states = read_key_states(require_readable=True)
            state = states.setdefault(kept_attempt_key(entry), {"last": {}})
            if socket_failure:
                state["socket_failures"] = 1
            if attempted and not result_transport(entry):
                counts = state.setdefault("delivery_copies", {})
                if reason == WORKER_UNCONFIRMED:
                    counts[_saved_mailbox_key(entry)] = counts.get(_saved_mailbox_key(entry), 0) + 1
                elif "review_notice" in entry:
                    _ = counts.setdefault(_saved_mailbox_key(entry), 1)
                else:
                    counts[_saved_mailbox_key(entry)] = 1
                if initial_receipt is not None and "review_notice" in entry and "claim_id" not in initial_receipt:
                    state.setdefault("kept_receipts", []).append(initial_receipt)
            write_key_states(states)
        _write_queue(path, kept)
        if initial_receipt is not None:
            review_hold.mark_kept(staff.StaffId(_saved_mailbox_key(entry).removeprefix(STAFF_PREFIX)))
        if len(kept) <= len(queues[0][1]):
            log_replaced_locked(queues[0][1], kept)
        if windowed:
            if window_states is not None:
                write_key_states(window_states)
        elif message.once_per_key and message.key is not None and not director_group:
            record_once_locked((message.key,))
        elif (kept_after_busy and not director_group and not retry_after_failure
              and message.key is not None and isinstance(recipient, StableRecipient)):
            states = read_key_states(require_readable=True)
            state = states.setdefault(message.key, {"last": {}})
            slots = {recipient.value}
            if "review_notice" in entry and "review_recipient" in entry:
                # The saved queue row now owns the count and the alert.
                _ = state.get("delivery_copies", {}).pop(entry["review_recipient"], None)
                slots.add(entry["review_recipient"])
            for slot in slots:
                if state["last"].get(slot, "") <= entry["time"]:
                    state["last"][slot] = entry["time"]
                    save_key_handoff(state, slot, entry["time"], HandoffWait.QUEUED, text_hash(entry["text"]))
            write_key_states(states)
            QUEUED_SLOTS[message.key, entry["time"]] = recipient.value
        if message.key is not None and isinstance(recipient, StableRecipient):
            for previous, entries in queues[1:]:
                remaining = [old for old in entries
                             if isinstance(old, QueueRowNeedsInspection)
                             or not (_matches_queued_key(old.message, message.key, recipient, own_path=False)
                                     or "review_notice" in entry and not active_kept(old.message)
                                     and old.message["key"] == message.key
                                     and old.message.get("review_notice") == entry["review_notice"])
                             or arrival_unsaved_locked(old.message)]
                if len(remaining) != len(entries):
                    _rewrite_queue(previous, remaining)
                    log_replaced_locked(entries, remaining)


def _write_queue(path: Path, kept: list[QueueRow]) -> None:
    """Keep the original bytes of every retained row."""
    mailbox = path.parent == STATE / "queue"
    marker = STATE / "socket-reply-queues" / path.name
    has_reply = mailbox and any(isinstance(row, ReadableQueueRow) and row.message.get("socket_reply")
                                and active_kept(row.message) for row in kept)
    if has_reply:
        marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        marker.touch(mode=0o600)
    if kept:
        write_bytes_atomic(path, b"".join(row.raw for row in kept))
    else:
        path.unlink(missing_ok=True)
    if mailbox and not has_reply:
        marker.unlink(missing_ok=True)


def _rewrite_queue(path: Path, kept: list[QueueRow]) -> None:
    _write_queue(path, kept)


def _queue_paths_for_address(to: str, membership: staff.StaffSnapshot | None = None) -> list[Path]:
    if to == USER:
        return [queue_path(to)]
    if to.startswith("uds:"):
        session = sessions.addressed(to, sessions.live_sessions())
        if session is None:
            return [queue_path(to)]
        current_session = session["sessionId"]
        destination = queue_path(session_key(session))
    elif to.startswith("session:"):
        current_session = to.removeprefix("session:")
        destination = queue_path(f"session-{current_session}")
    else:
        try:
            return [queue_for(to, membership=membership)]
        except ValueError:
            return []
    paths = [destination, queue_path(to)]
    try:
        membership = staff.snapshot() if membership is None else membership
    except staff.StaffUnreadable:
        return list(dict.fromkeys(paths))
    member = membership.by_current_session(current_session)
    if member is not None:
        paths.append(queue_path(staff_queue_key(member.id)))
    return list(dict.fromkeys(paths))


def remove_queued_key(to: str, key: str, *,
                      recipient: StableRecipient | TransportQueueOwner = TRANSPORT_QUEUE_OWNER,
                      order: QueueOrder | LegacyQueueOrder = LEGACY_QUEUE_ORDER,
                      membership: staff.StaffSnapshot | None = None,
                      push: PushIdentity | None = None) -> int:
    """Remove matching copies no newer than the delivered send."""
    paths = _queue_paths_for_address(to, membership)
    removed = 0
    with locked():
        candidates = (list(dict.fromkeys([*paths, *(STATE / "queue").glob("*.jsonl")]))
                      if isinstance(recipient, StableRecipient) else paths)
        for path in candidates:
            try:
                entries = _read_queue_rows(path)
            except (OSError, UnicodeError):
                if path in paths:
                    raise
                continue
            kept = [entry for entry in entries
                    if isinstance(entry, QueueRowNeedsInspection)
                    or not (_matches_queued_key(entry.message, key, recipient, own_path=path in paths, push=push)
                            and _queued_not_newer(entry.message, order))
                    or arrival_unsaved_locked(entry.message)]
            if len(kept) != len(entries):
                _rewrite_queue(path, kept)
                log_replaced_locked(entries, kept)
            removed += len(entries) - len(kept)
    return removed


def retire(to: str, sender: str, key: str) -> int:
    """Remove copies for a manual command without a Question reference."""
    return _retire_queue(to, PushIdentity(sender, key))


def _retire_queue(to: str, identity: PushIdentity) -> int:
    """Remove obsolete messages for the selected queue owner."""
    if to == USER:
        owner, direct = USER, queue_path(USER)
    elif to.startswith("session:"):
        owner, direct = to, queue_path(f"session-{to[8:]}")
    elif to.startswith("uds:"):
        owners = {row["sessionId"] for row in sessions.live_sessions() if row["messagingSocketPath"] == to[4:]}
        if len(owners) != 1:
            return 0
        conversation = owners.pop()
        owner, direct = f"session:{conversation}", queue_path(f"session-{conversation}")
    else:
        member = sessions.staff_recipient(to, staff.snapshot())
        if not isinstance(member, staff.StaffRow):
            return 0
        owner = staff_queue_key(member.id)
        direct = queue_path(owner)

    removed = 0
    with locked():
        paths = dict.fromkeys((direct, queue_path(to), *(STATE / "queue").glob("*.jsonl")))
        for path in paths:
            if identity.question is not None:
                operation_deadline.check()
            try:
                entries = _read_queue_rows(path)
            except (OSError, UnicodeError):
                if path in (direct, queue_path(to)):
                    raise
                continue
            kept: list[QueueRow] = []
            retired: list[QueuedMessage] = []
            for row in entries:
                if isinstance(row, QueueRowNeedsInspection):
                    kept.append(row)
                    continue
                entry = row.message
                saved = _saved_mailbox_key(entry)
                legacy_owner = (path == direct and "stable_recipient" not in entry and "claude_recipient" not in entry
                                and not entry["to"].startswith(("uds:", "session:", "staff:")))
                queued = queued_push_identity(entry)
                if to == USER:
                    matched = queued == identity
                else:
                    matched = queued.question is None and (entry["key"] == identity.key
                        or entry["key"] is None and entry["from"] == identity.sender)
                if (saved == owner or legacy_owner) and matched:
                    retired.append(entry)
                    removed += 1
                else:
                    kept.append(row)
            if len(kept) != len(entries):
                if identity.question is not None:
                    operation_deadline.check()
                _rewrite_queue(path, kept)
                for item in retired:
                    log_kept_locked(item, "removed", "manual retirement")
                settle_queue_waits_locked(retired, None)
    return removed


def cancel_user_push(identity: PushIdentity) -> tuple[int, str]:
    """Stop the user's emergency push sent with key, through the same channel user() sends on."""
    code, out, err = run([sys.executable, str(USER_CHANNEL), "cancel", "--exact-tag-key",
                         "--source", identity.sender, identity.tag_key], "",
                         operation_deadline.remaining(user_cancel_timeout()))
    key = identity.key
    if code == 0 and "pushover: nothing to cancel" in out:
        return 0, f"nothing to cancel: no emergency push for {key} is repeating"
    if code == 0:
        return 0, f"cancelled: the emergency push for {key} stopped"
    why = one_line(err or out) or ("timed out" if code is None else f"exit {code}")
    return EXIT["failed"], f"FAILED: the emergency push for {key} may still repeat: {why}"


def retire_user(identity: PushIdentity) -> tuple[int, list[str]]:
    """`retire --to user`: drop the queued and kept copies, forget the key's last send, cancel the push."""
    if identity.question is not None:
        code, line = retire_recorded_question(identity, emergency=True)
        return code, [line]
    removed = _retire_queue(USER, identity)
    # The event is over: a new send with the key pushes at once.
    forget_sent(identity)
    try:
        dropped = silence.drop(identity)
        drop_line = f"dropped {dropped} kept push{'es' if dropped != 1 else ''}"
        failed = False
    except silence.RemoteDropFailed as error:
        drop_line = f"FAILED: {error}"
        failed = True
    code, line = cancel_user_push(identity)
    return EXIT["failed"] if failed else code, [f"retired {removed} queued message{'s' if removed != 1 else ''}", drop_line, line]


def retire_question_copies(identity: PushIdentity, *, emergency: bool) -> str:
    """Drop copies and cancel tagged repeats while the silence lock is held."""
    removed = _retire_queue(USER, identity)
    dropped = silence.drop_locked(identity)
    result = f"retired {removed} queued and {dropped} kept copies for {identity.sender} / {identity.key}"
    if emergency:
        code, line = cancel_user_push(identity)
        if code != 0:
            raise OSError(f"{result}. {line}")
    forget_sent(identity)
    return result


# ---------------------------------------------------------------------------
# Emergency pushes that clear by themselves (--clears-when, clear-check)
# ---------------------------------------------------------------------------


class Emergency(TypedDict):
    key: str
    sender: str
    # The --clears-when shell command; it runs on this machine.
    check: str
    # The host that posted the push, where its retire runs.
    machine: str
    # UTC ISO times.
    sent: str
    expires: str
    question: NotRequired[push_reference.QuestionReference]


EMERGENCY_FIELDS = ("key", "sender", "check", "machine", "sent", "expires")


def read_emergencies() -> list[Emergency]:
    """The live emergency records; the caller holds the lock."""
    try:
        text = (STATE / EMERGENCIES).read_text(encoding="utf-8")
    except OSError:
        return []
    records: list[Emergency] = []
    for item in as_list(loads(text)):
        record = as_dict(item)
        if all(isinstance(record.get(field), str) for field in EMERGENCY_FIELDS):
            records.append(cast(Emergency, cast(object, record)))
    return records


def write_emergencies(records: list[Emergency]) -> None:
    """Write the records under the lock; no records removes the file, so the notifier tick runs nothing."""
    path = STATE / EMERGENCIES
    if records:
        write_atomic(path, json.dumps(records, indent=2) + "\n")
    else:
        path.unlink(missing_ok=True)


def record_emergency(record: Emergency) -> None:
    """Keep a sent emergency push for clear-check."""
    with locked():
        _record_emergency_locked(emergency_identity(record), record)


def _record_emergency_locked(identity: PushIdentity, record: Emergency) -> None:
    """Replace one clearing record while the caller holds the state lock."""
    kept = [old for old in read_emergencies() if emergency_identity(old) != identity]
    write_emergencies([*kept, record])


def check_exit(command: str, timeout: float) -> int | None:
    """Run a --clears-when check with no stdin; its exit code, or None when it ran past the timeout."""
    with subprocess.Popen(["/bin/sh", "-c", command], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, cwd=Path.home(), start_new_session=True) as process:
        try:
            return process.wait(timeout)
        except subprocess.TimeoutExpired:
            try:
                process_group.send_process_group(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            _ = process.wait()
            return None


def emergency_identity(record: Emergency) -> PushIdentity:
    return PushIdentity(record["sender"], record["key"], push_reference.read_reference(record.get("question")))


def retire_record(identity: PushIdentity, host: str) -> tuple[int, str]:
    """Retire the push as `retire --to user` does, on the host that posted it; the exit code and the cancel line."""
    if identity.question is not None:
        return retire_recorded_question(identity, emergency=True)
    if host == machine():
        code, lines = retire_user(identity)
        return code, lines[-1]
    # This host holds the key's window (remote() sends --repeat-minutes 0); the posting host holds the keys.
    forget_sent(identity)
    forwarded = shlex.join(["retire", "--to", USER, "--from", identity.sender, "--key", identity.key, "--exact-tag-key"])
    budget = user_cancel_timeout() + conf.read("send").number("remote_transport_seconds")
    code, out, err = peer_reach.run(host, [f"{REMOTE} {forwarded}"], lambda command: run(command, "", budget))
    lines = out.strip().splitlines()
    last = next((line for line in lines if line.startswith("FAILED:")), lines[-1] if lines else "")
    if code == 0:
        return 0, f"on {host}: {last}"
    why = one_line(err or last) or ("timed out" if code is None else f"exit {code}")
    return EXIT["failed"], f"on {host}: the emergency push for {identity.key} may still repeat: {why}"


def retire_recorded_question(identity: PushIdentity, *, emergency: bool = False) -> tuple[int, str]:
    """Retire copies that belong to the specified Question opening."""
    question = identity.question
    assert question is not None
    if not silence.on_mac():
        try:
            return 0, question_pushes.retire_matching(identity, emergency=emergency)
        except (OSError, ValueError) as error:
            return EXIT["failed"], str(error)
    command = shlex.join(["question-push-clear", identity.sender, identity.key, json.dumps(question.reference),
                          *(["--emergency"] if emergency else [])])
    code, out, err = run([*silence.SSH, f"{REMOTE} {command}"], "",
                         user_cancel_timeout() + conf.read("send").number("remote_transport_seconds"))
    if code == 0:
        forget_sent(identity)
        return 0, out.strip()
    return EXIT["failed"], one_line(err or out) or "natedev did not confirm Question push retirement"


@contextmanager
def clear_check_turn() -> Generator[bool]:
    """True when this run holds the clear-check turn; a run that finds another in progress skips."""
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / ".clear-check.lock", "w", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


class ConfiguredCheckTimeout(Enum):
    CURRENT = "current"


def clear_check(timeout: float | ConfiguredCheckTimeout = ConfiguredCheckTimeout.CURRENT) -> tuple[int, list[str]]:
    """Retire each live emergency push whose check passes and drop the expired ones; never pushes.

    The lock is not held while checks and retires run: a retire takes it, and a send must not wait on a check.
    """
    timeout = check_timeout() if isinstance(timeout, ConfiguredCheckTimeout) else timeout
    if not (STATE / EMERGENCIES).exists():
        return 0, []
    with clear_check_turn() as turn:
        if not turn:
            return 0, ["clear-check: another run is in progress"]
        with locked():
            records = read_emergencies()
        code = 0
        lines: list[str] = []
        done: list[Emergency] = []
        zone = user_zone()
        for record in records:
            name = f"{record['key']} from {record['sender']}"
            expires = datetime.fromisoformat(record["expires"])
            if now() >= expires and not record["key"].startswith("github.keys_cold:"):
                done.append(record)
                lines.append(f"dropped: {name}: its push expired at {expires.astimezone(zone):%H:%M:%S %Z}")
                continue
            exit_code = check_exit(record["check"], timeout)
            if exit_code is None:
                lines.append(f"kept: {name}: its check ran past {timeout:g} s and was stopped")
            elif exit_code != 0:
                lines.append(f"kept: {name}: its check exits {exit_code}")
            else:
                retired, line = retire_record(emergency_identity(record), record["machine"])
                if retired == 0:
                    done.append(record)
                    lines.append(f"retired: {name}: its check passed; {line}")
                else:
                    code = retired
                    lines.append(f"FAILED: {name}: its check passed, but {line.removeprefix('FAILED: ')}")
        # A file with no records goes too, so the notifier tick stops running this.
        if done or not records:
            with locked():
                write_emergencies([record for record in read_emergencies() if record not in done])
        return code, lines


def append_record(path: Path, entry: LogEntry | SocketRecoveryAttempt | RelayMismatch, *, durable: bool = False) -> None:
    """Append under the state lock; recovery records must survive a stopped drain."""
    with locked():
        repeat_guard.append_jsonl(path, entry, durable=durable)


def log_replaced_locked(original: list[QueueRow], kept: list[QueueRow]) -> None:
    remaining = {id(row) for row in kept}
    for row in original:
        if id(row) not in remaining and isinstance(row, ReadableQueueRow):
            log_kept_locked(row.message, "removed", "a newer send replaced the queued copy")


def log_kept_locked(item: QueuedMessage, event: str, detail: str, *, parked: bool = False) -> None:
    if not (parked or active_kept(item)) or "kept_id" not in item:
        return
    outcome: Outcome = "sent" if event in ("delivered", "handoff") else "skipped" if event == "removed" else "kept"
    if event == "handoff" and item["reason"] == RUN_RESULT:
        outcome = "kept"
        detail = "The director took the run result. The worker did not confirm delivery."
    elif event == "handoff" and ("initial_receipt" in item or "review_notice" in item):
        outcome = "kept"
        detail = "The director took the message. The original recipient did not confirm delivery."
    try:
        entry: LogEntry = {"time": now().isoformat(), "machine": machine(), "from": item["from"], "to": item["to"],
                           "key": item["key"], "summary": item["summary"], "text": item["text"],
                           "outcome": outcome, "detail": detail, "kept_id": item["kept_id"], "kept_event": event}
        repeat_guard.append_jsonl(STATE / "log.jsonl", entry)
    except Exception as error:
        repeat_guard.warn(f"message accounting: {error}")


def log_attempt(options: Options, message: Message, result: Result, started: datetime,
                route: Route = NO_CLAUDE_ROUTE, *, peer_host: str = "") -> None:
    """Keep the transport result for retry decisions. Log who still holds the body."""
    if options.no_accounting:
        return
    if (result.outcome in ("failed", "refused") or isinstance(result, UncertainRelayDelivery)) and options.retains_body:
        result = result._replace(outcome="kept")
    if options.failure_log is not None and result.outcome in ("failed", "refused"):
        options.failure_log.append((message, started, route, peer_host))
        return
    log(message, result, started, route)
    watch_postmaster_result(message, route)


def log_unrouted_kept(options: Options, reason: str) -> None:
    if options.retains_body and not options.no_accounting:
        message = Message(options.to, options.sender or "send.py", options.summary or "", options.text or "", options.key)
        log(message, Result("kept", reason), now())


def log(message: Message, result: Result, at: datetime, route: Route = NO_CLAUDE_ROUTE, *,
        kept_event: str = "", require_saved: bool = False) -> None:
    entry: LogEntry = {"time": at.isoformat(), "machine": machine(), "from": message.sender, "to": result.receiver or message.to,
                       "key": message.key, "summary": message.text.strip().splitlines()[0] if message.text.strip()
                       else message.summary, "text": message.text, "outcome": result.outcome, "detail": result.detail}
    if isinstance(result, MoveRelayQueued) or (result.outcome in ("failed", "pending") and isinstance(
            result, (UncertainRelayDelivery, WorkerMessageUnconfirmed, UnconfirmedPush))):
        entry["outcome"] = "unconfirmed"
        if result.detail.startswith("Failed"):
            entry["detail"] = "Delivery unconfirmed. " + result.detail.removeprefix("Failed to send to ")
    if kept_event:
        entry["kept_event"] = kept_event
    entry["sender_native_id"] = sender_native_id(message.stamp)
    entry["human"] = message.human
    if message.review_ask:
        entry["review_ask"] = message.review_ask
    if isinstance(route, ClaudeRoute):
        entry["via"] = route.via
        entry["postmaster"] = route.postmaster
        entry["seconds"] = round(route.seconds, 3)
    asks = STATE / review_hold.REVIEW_ASK_LOG
    try:
        with ExitStack() as locks:
            # Keep the first Ask scan in sync when possible. A busy state lock must not discard the message row.
            with suppress(review_hold.MessageStateBusy):
                _ = locks.enter_context(locked())
            repeat_guard.append_jsonl(STATE / "log.jsonl", entry,
                                      durable=require_saved or message.key is not None and message.key.startswith("socket-recovery:"))
            # Before its first read, the Ask log does not exist; that read takes this entry from the message log.
            if not kept_event and review_hold.is_review_ask(message.text) and asks.exists():
                repeat_guard.append_jsonl(asks, entry)
    except Exception as error:
        if require_saved:
            raise
        repeat_guard.warn(f"message accounting: {error}")


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------


@contextmanager
def delivery_turn(message: Message, *, once: bool = False, codex_pane: bool = False) -> Generator[bool]:
    """Lock a key, a key and logical recipient, or a key and pane."""
    if message.key is None:
        yield True
        return
    directory = STATE / "delivery-locks"
    directory.mkdir(parents=True, exist_ok=True)
    identity = json.dumps(["codex-pane", message.key, message.to] if codex_pane
                          else [message.key] if once else [message.key, message.to])
    path = directory / (hashlib.sha256(identity.encode()).hexdigest() + ".lock")
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        # A nonblocking contender can open the old inode just before the owner removes it.
        if not os.fstat(lock.fileno()).st_nlink:
            yield False
            return
        try:
            yield True
        finally:
            path.unlink(missing_ok=True)
            fcntl.flock(lock, fcntl.LOCK_UN)


ONCE_ACCEPTED = "the earlier copy has durable acceptance"
BROADCAST_RECIPIENT_CHANGED = "the saved recipient is no longer a test role"
DURABLE_ACCEPTANCE = "durable acceptance. "
BEFORE_ACCEPTANCE = "delivery did not start. "
ONCE_REMOTE_UNCONFIRMED = "the earlier remote delivery is unconfirmed"
DIRECTOR_FALLBACK_PREFIX = "director-fallback:"


def is_once_accepted_skip(detail: str) -> bool:
    return detail in (ONCE_ACCEPTED, HANDOFF_UNREAD, "the earlier copy has confirmed delivery")


def key_window_skip_reason(key: str, address: str, last: str, minutes: float) -> str:
    """A keyed repeat window skips a send only after a sent or kept copy of that key."""
    return f"key {key!r} last sent to {address} at {last}, inside its {minutes:g}-minute window"


def is_key_window_skip(detail: str, key: str) -> bool:
    return detail.startswith(f"key {key!r} last sent to ")


def accept_once_locked(states: KeyStates, key: str) -> None:
    """Save the first receipt and end the waits for the words it delivered."""
    receipt = states[key]
    if receipt.get("once_accepted"):
        return
    receipt["once_accepted"] = True
    files = review_hold.PauseFiles.for_key(key)
    if files is None or receipt.get("once_confirmed"):
        return
    try:
        _ = files.sealed_path.stat()
    except FileNotFoundError:
        # Only the receiving machine has the sealed file.
        return
    remaining = files.late_messages() if key == files.continuation_key else files.uncovered_messages()
    if remaining:
        return

    # Each recipient has one open file. A new pause before the seal keeps its words.
    # The receipt already marks the transaction as changed. Avoid copying every record.
    addresses = {files.identity, staff_queue_key(files.identity), *receipt["last"]}
    records = states.records if isinstance(states, review_hold.KeyChanges) else states
    for name, saved in review_hold.scan_records(records):
        if "handoffs" not in saved and "pause_acceptance" not in saved:
            continue
        state = records[name]
        for address, handoff in tuple(state.get("handoffs", {}).items()):
            if handoff["wait"] != HandoffWait.RESUME:
                continue
            origin = review_hold.PauseFiles.for_key(handoff.get("resume_key", ""))
            matches = origin.identity == files.identity if origin is not None else address in addresses
            if matches:
                save_key_handoff(state, address, handoff["accepted_at"], None)
        if "pause_acceptance" in state:
            legacy = state["pause_acceptance"]
            for address in addresses:
                _ = legacy.pop(address, None)
            if not legacy:
                del state["pause_acceptance"]


def record_once_locked(keys: Iterable[str], *, require_readable: bool = False, states: KeyStates | None = None) -> None:
    keys = tuple(keys)
    if not keys:
        return
    if states is None:
        states = read_key_states(require_readable=require_readable or any(
            review_hold.PauseFiles.for_key(key) is not None for key in keys))
    changed = False
    for key in keys:
        state = states.setdefault(key, {"last": {}})
        if not state.get("once_accepted"):
            accept_once_locked(states, key)
            changed = True
        if "once_remote" in state:
            del state["once_remote"]
            _ = state.pop("once_remote_notified", None)
            changed = True
        if "once_delivery_interrupted" in state:
            del state["once_delivery_interrupted"]
            changed = True
        if "legacy_worker_pane" in state:
            del state["legacy_worker_pane"]
            changed = True
        if "codex_batch_queue" in state:
            target = state.pop("codex_batch_queue")
            if "arrival" in target:
                state["arrival"] = target["arrival"]
            changed = True
        if "codex_batch_pane" in state:
            del state["codex_batch_pane"]
            changed = True
        if "batch_submission" in state:
            del state["batch_submission"]
            changed = True
    if changed:
        write_key_states(states)


def record_once(key: str) -> None:
    with locked():
        record_once_locked((key,))


def queued_once(entry: QueuedMessage) -> bool:
    key = entry["key"]
    return key is not None and (entry.get("once_per_key") is True or key.startswith("agents-resume:"))


@dataclass(frozen=True)
class DirectorGroupArchive:
    reason: str
    messages: tuple[review_hold.ReviewMessage, ...]
    relay_limit_reached: bool


def read_director_group_archive(path: Path, group_id: str) -> DirectorGroupArchive:
    try:
        saved = as_dict(cast(object, json.loads(path.read_text(encoding="utf-8"))))
    except RecursionError as error:
        raise ValueError(f"director group record is too deeply nested at {path}") from error
    reason = as_str(saved.get("reason"))
    messages = saved.get("messages")
    expired = saved.get("relay_limit_reached", False)
    if (saved.get("id") != group_id or not reason or not isinstance(messages, list)
            or not isinstance(expired, bool)):
        raise ValueError(f"invalid director group record at {path}")
    records = cast(list[object], messages)
    for item in records:
        fields = as_dict(item)
        sent = fields.get("sent")
        if (not isinstance(fields.get("sender"), str) or not isinstance(fields.get("text"), str)
                or not isinstance(sent, (int, float)) or isinstance(sent, bool)
                or not isinstance(fields.get("once_per_key", False), bool)
                or any(not isinstance(fields.get(name, ""), str)
                       for name in ("native_id", "key", "key_recipient", "message_id", "sender_staff_id"))):
            raise ValueError(f"invalid director group message at {path}")
    try:
        return DirectorGroupArchive(reason, review_hold.read_review_messages(records), expired)
    except OverflowError as error:
        raise ValueError(f"invalid director group message at {path}") from error


def director_archive_for_release(archive: Path, batch: review_hold.ReservedMessageBatch) -> DirectorGroupArchive | Result | None:
    try:
        saved = read_director_group_archive(archive, batch.id)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        return Result("retry", f"the undeliverable group record is unreadable at {archive}: {error}")
    if saved.relay_limit_reached and "delivery_copies" not in read_key_states(
            require_readable=True).get(batch.receipt, {"last": {}}):
        # An older archive must not block a new receipt.
        archive.unlink()
        sync_folder(archive.parent)
        return None
    return saved


def director_group_has_pending_claim(state: KeyState, *, include_early: bool = False) -> bool:
    return any(isinstance(attempt, dict) and attempt.get("once_per_key") and "postmaster" in attempt
               and (include_early or director_relay_limit_reached(attempt))
               for attempt in state.get("pending", {}).values())


def director_group_receipt_blocked(key: str, states: KeyStates, *, receipt_query: bool = False) -> bool:
    if not key.startswith("producer-batch:") or key.count(":") != 1:
        return False
    group_id = key.removeprefix("producer-batch:")
    state = states.get(key, {"last": {}})
    try:
        if state.get("director_relay_expired"):
            return True
        reservation = review_hold.reserved_batch_path(group_id)
        name = file_name(key)
        if reservation is not None:
            if not reservation.name.startswith(review_hold.DIRECTOR_BATCH_PREFIX):
                return False
            if (not (state.get("once_accepted") or state.get("once_confirmed"))
                    and director_group_has_pending_claim(state, include_early=receipt_query)):
                return True
            archive = reservation.with_suffix(".undeliverable") / name
        else:
            archive = review_hold.find_director_group_archive(name)
        return archive is not None and read_director_group_archive(archive, group_id).relay_limit_reached
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True


def director_queue_entry_blocked(entry: QueuedMessage) -> bool:
    key = entry["key"]
    return (key is not None and key.startswith("producer-batch:") and queued_once(entry)
            and director_group_receipt_blocked(key, read_key_states()))


def once_accepted(key: str) -> bool:
    with locked():
        return _once_accepted_locked(key)


def _once_accepted_locked(key: str) -> bool:
    return accepted_in_state(read_key_states(), key)


def accepted_in_state(states: KeyStates, key: str) -> bool:
    state = states.get(key, {"last": {}})
    return bool(state.get("once_accepted") or state.get("once_confirmed"))


def recover_once(key: str) -> bool:
    states = read_key_states()
    if director_group_receipt_blocked(key, states):
        return False
    state = states.get(key, {"last": {}})
    if state.get("once_accepted") or state.get("once_confirmed"):
        return True
    kept = review_hold.kept_once(key)
    with locked():
        states = read_key_states()
        if director_group_receipt_blocked(key, states):
            return False
        state = states.get(key, {"last": {}})
        if state.get("once_accepted") or state.get("once_confirmed"):
            return True
        if kept:
            record_once_locked((key,))
            return True
        for path in (STATE / "queue").glob("*.jsonl"):
            try:
                messages = read_queue(path)
            except (OSError, UnicodeError):
                continue
            if any(item["key"] == key and queued_once(item) for item in messages):
                record_once_locked((key,))
                return True
    return False


def director_recipient(row: staff.StaffRow | None) -> staff.StaffRow | NoStaffRecipient:
    if row is not None and base_kind(row.kind) in staff.PAUSE_MESSAGE_KINDS:
        return row
    return NoStaffRecipient()


def current_director_hold(identity: staff.StaffId) -> review_hold.DirectorPauseHold | review_hold.NoDirectorPause:
    current = staff.authority_snapshot().by_id(identity)
    if current is None:
        return review_hold.NoDirectorPause()
    return review_hold.director_pause(current, directory=STATE)


def current_pause_followup_pending(files: review_hold.PauseFiles) -> bool:
    if not files.sealed_path.exists() or not files.path.exists():
        return False
    with review_hold.pause_lock(files.identity):
        current = staff.authority_snapshot().by_id(files.identity)
        pending = current.resume_pending if current is not None else staff.NoPendingResume()
        return (isinstance(pending, staff.ResumePending) and pending.key == files.continuation_key
                and files.followup_pending(STATE))


def queued_pause_message(entry: QueuedMessage, identity: str) -> review_hold.PauseHeldMessage:
    try:
        sent = datetime.fromisoformat(entry["time"]).timestamp()
    except (OSError, OverflowError, ValueError):
        sent = now().timestamp()
    message = review_hold.ReviewMessage(entry.get("shown_sender", entry["from"]),
        sent,
        delivery_preview(entry["text"], urgent=entry.get("urgent", False)),
        entry.get("sender_native_id", "unavailable"), key=entry["key"] or "",
        key_recipient=entry.get("review_recipient", ""), once_per_key=queued_once(entry), arrival_warning=entry.get("arrival_warning", False))
    return review_hold.PauseHeldMessage.queued(message, identity)


def remote_once_receipt(destination: OnceRemoteDestination, key: str) -> bool:
    """Read the peer receipt without resolving the recipient."""
    command = ["ssh", "-o", "BatchMode=yes", destination["host"],
               f"{REMOTE} {shlex.join(['once-receipt', key])}"]
    try:
        code, out, _ = run(command, "", conf.read("send").number("remote_transport_seconds"))
    except OSError:
        return False
    result = send_outcome(code, out)
    return (not isinstance(result, UnconfirmedSendOutcome) and result.header.outcome == "skipped"
            and result.header.detail == ONCE_ACCEPTED)


def repeat_window_applies(message: Message) -> bool:
    return message.message_kind is not review_hold.SessionMessageKind.USER_ANNOUNCEMENT


def with_staff_session_aliases(message: Message, recipient: ClaudeRecipientIdentity | NoRelayReplyMailbox,
                               membership: staff.StaffSnapshot, repeat: timedelta | None) -> Message:
    if message.key is None or repeat is None or not isinstance(recipient, StaffClaudeRecipient):
        return message
    addresses = [recipient.current.address, f"session:{recipient.staff_id}"]
    row = membership.by_id(recipient.staff_id)
    if row is not None:
        addresses.extend(f"session:{receipt.native_session}" for receipt in row.owner_receipts
                         if receipt.staff_id == row.id and receipt.family == "claude")
    return replace(message, staff_session_aliases=tuple(dict.fromkeys(addresses)))


def staff_session_delivery(message: Message, state: KeyState, pending: Mapping[str, PendingDelivery],
                           repeat: timedelta | None, at: datetime) -> RepeatAccepted | None:
    """Check completed session deliveries without claiming the native queue or its pending sends."""
    if not message.staff_session_aliases or repeat is None or message.key is None or not repeat_window_applies(message):
        return None
    for address in message.staff_session_aliases:
        last = state["last"].get(address)
        if last is None or accepted_wait(state, address, last) is not None:
            continue
        attempt = pending.get(address)
        if attempt is not None and attempt["started"] == last:
            reservation = attempt.get("postmaster")
            if not reservation or reservation["stage"] != "resolved" or reservation["outcome"] != "delivered":
                continue
        if at - datetime.fromisoformat(last) < repeat:
            return RepeatAccepted(key_window_skip_reason(message.key, address, last, repeat.total_seconds() / 60))
    return None


def recorded_delivery(message: Message, repeat: timedelta | None, at: datetime, *,
                      live: bool = False, aliases: tuple[str, ...] = (), push: PushIdentity | None = None,
                      resume_key: str = "", draining: bool = False
                      ) -> ClaimGranted | RepeatAccepted | RepeatPending:
    """Read prior delivery evidence before the next transport attempt."""
    if message.key is None:
        return ClaimGranted()
    state = read_key_states().get(message.key, {"last": {}})
    if "acknowledged" in state:
        return RepeatAccepted(acknowledged_skip_reason(message.key, state["acknowledged"]))
    addresses = (message.to, *aliases, *message.producer_repeat_aliases)
    pending = pending_deliveries(state)
    if codex_pane_unconfirmed(pending, addresses, at, repeat):
        return RepeatCodexPanePending(CODEX_PANE_UNCONFIRMED)
    if push is not None:
        addresses = (push_slot(state, push),)
    if not draining and (copy := waiting_copy(message, state, addresses, resume_key=resume_key)):
        return copy
    if repeat is not None and repeat_window_applies(message):
        for address in dict.fromkeys(addresses):
            last = state["last"].get(address)
            attempt = pending.get(address)
            reservation = attempt.get("postmaster") if attempt is not None else None
            if last is None or (attempt is not None and attempt["started"] == last
                    and not (reservation is not None and reservation["stage"] == "resolved"
                             and reservation["outcome"] == "delivered")):
                continue
            if expired_review_guard_hold(message, state, address, last, at):
                continue
            if at - datetime.fromisoformat(last) < repeat:
                if live:
                    return RepeatAccepted(still_live(message.key, message.sender, datetime.fromisoformat(last), repeat,
                                                     push=push))
                minutes = repeat.total_seconds() / 60
                return RepeatAccepted(
                    key_window_skip_reason(message.key, USER if push else address, last, minutes),
                    accepted_wait(state, address, last))
        if prior := staff_session_delivery(message, state, pending, repeat, at):
            return prior
    return ClaimGranted()


def copy_waits(states: KeyStates, key: str) -> bool:
    """Tell if the record of a keyed send names a saved copy that did not arrive yet."""
    state = states.get(key)
    return state is not None and any(accepted_wait(state, address, accepted) is not None
                                     for address, accepted in state["last"].items())


def confirmed_skip(message: Message, repeat: timedelta | None, at: datetime, *,
                   live: bool = False, aliases: tuple[str, ...] = (), push: PushIdentity | None = None) -> str | None:
    """Return the reason when an earlier delivery has confirmed acceptance."""
    evidence = recorded_delivery(message, repeat, at, live=live, aliases=aliases, push=push)
    return evidence.reason if isinstance(evidence, RepeatAccepted) else None


def accepted_wait(state: KeyState, address: str, timestamp: str) -> HandoffWait | None:
    handoff = state.get("handoffs", {}).get(address)
    if handoff is not None and handoff["accepted_at"] == timestamp:
        return HandoffWait(handoff["wait"])
    return HandoffWait.RESUME if state.get("pause_acceptance", {}).get(address) == timestamp else None


def waiting_copy(message: Message, state: KeyState, addresses: tuple[str, ...], *,
                 resume_key: str = "") -> RepeatAccepted | None:
    """Check saved copies separately from attempts that a sender still owns."""
    if message.once_per_key or not repeat_window_applies(message):
        return None
    for address in addresses:
        handoff = state.get("handoffs", {}).get(address)
        if handoff is None or handoff["accepted_at"] != state["last"].get(address):
            continue
        wait = HandoffWait(handoff["wait"])
        if (wait in (HandoffWait.QUEUED, HandoffWait.BATCH)
                or wait is HandoffWait.RESUME and resume_key and handoff.get("resume_key") == resume_key):
            if handoff.get("text_hash") == text_hash(message.text):
                return RepeatAccepted(ONE_COPY_WAITS, wait)
    return None


def expired_review_guard_hold(message: Message, state: KeyState, address: str, timestamp: str, at: datetime) -> bool:
    if not message.review_delivery or accepted_wait(state, address, timestamp) is not HandoffWait.HELD:
        return False
    limits = repeat_guard.configuration()
    return (not isinstance(limits, repeat_guard.Limits)
            or (at - datetime.fromisoformat(timestamp)).total_seconds() >= limits.window_seconds)


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def save_key_handoff(state: KeyState, slot: str, timestamp: str, wait: HandoffWait | None,
                     digest: str = "", *, resume_key: str = "") -> None:
    if wait is not None:
        handoff = KeyHandoff(accepted_at=timestamp, wait=wait, text_hash=digest)
        if resume_key:
            handoff["resume_key"] = resume_key
        state.setdefault("handoffs", {})[slot] = handoff
    if wait is None and "handoffs" in state:
        _ = state["handoffs"].pop(slot, None)
        if not state["handoffs"]:
            del state["handoffs"]
    if "pause_acceptance" in state:
        _ = state["pause_acceptance"].pop(slot, None)
        if not state["pause_acceptance"]:
            del state["pause_acceptance"]


def review_arrived(receipts: list[RelayTranscriptReceipt], *, check_transcripts: bool = True) -> bool:
    for receipt in receipts:
        if "delivery_id" in receipt:
            result = postmaster.receipt(STATE, receipt["delivery_id"])
            if (not isinstance(result, postmaster.ResultPending) and result["outcome"] == "delivered"
                    and result.get("session_id", receipt["session"]) == receipt["session"]):
                return True
    if not check_transcripts:
        return False
    with operation_deadline.within(time.monotonic() + 3):
        groups: dict[str, list[RelayTranscriptReceipt]] = {}
        for item in reversed(receipts):
            if "body_sha256" in item and "sent_at" in item:
                groups.setdefault(item["session"], []).append(item)
        for session, group in groups.items():
            try:
                if relay_body_received(group, sessions.transcript_locations(session)):
                    return True
            except (OSError, ValueError, subprocess.SubprocessError):
                continue
        return any(relay_transcript_received(item) for item in reversed(receipts) if "body_sha256" not in item)


def saved_review_receipts(saved: KeyStates, key: str, person: str, attempt_key: str = "") -> list[RelayTranscriptReceipt]:
    """Include earlier groups, the last missed group and the current attempt."""
    state = saved.get(key, {"last": {}})
    proofs: list[RelayTranscriptReceipt] = []
    for address in (person,) if attempt_key else (person, staff_queue_key(staff.StaffId(person))):
        proofs.extend(state.get("review_receipts", {}).get(address, []))
        if missed := state.get("missed_reviews", {}).get(address):
            proofs.extend(missed.get("receipts", []))
        notice = state.get("review_notices", {}).get(address)
        if notice or attempt_key:
            attempt = attempt_key or f"kept-attempt:{notice}"
            proofs.extend(saved.get(attempt, {"last": {}}).get("kept_receipts", []))
    return proofs


def queued_review_arrived(entry: QueuedMessage) -> bool:
    proofs = saved_review_receipts(read_key_states(require_readable=True), entry["key"] or "",
                                   entry.get("review_recipient", ""), kept_attempt_key(entry))
    if "initial_receipt" in entry and entry["initial_receipt"] not in proofs:
        proofs.append(entry["initial_receipt"])
    return review_arrived(proofs)


def clear_review_claim(state: KeyState, mailbox: str, receipts: list[RelayTranscriptReceipt]) -> bool:
    pending = pending_deliveries(state).get(mailbox)
    claim = pending.get("postmaster") if pending else None
    if claim and claim["stage"] == "relay-unconfirmed" and any(
            claim["entry_id"] == item.get("claim_id", item.get("delivery_id")) for item in receipts):
        _ = state.get("pending", {}).pop(mailbox, None)
        return True
    return False


def review_copies(key: str, person: str, *, states: KeyStates | None = None) -> int:
    """Return the saved count for this person's current group."""
    if states is None:
        states = read_key_states(require_readable=True)
    state = states.get(key, {"last": {}})
    notice = state.get("review_notices", {}).get(person)
    if not notice:
        return 0
    attempt = states.get("kept-attempt:" + notice, {"last": {}})
    counts = attempt.get("delivery_copies", {})
    return max(state.get("delivery_copies", {}).get(person, 0), max(counts.values(), default=0))


def set_list_alert(key: str, person: staff.StaffId, *, accepted: bool) -> None:
    """One alert covers the List and the sender. A new List group permits a new alert of the sender."""
    with key_states(require_readable=True) as states:
        notices = states.get(key, {"last": {}}).get("review_notices", {})
        notice = notices.get(person) or notices.get(staff_queue_key(person))
        if not accepted:
            _ = states.pop(f"kept-handoff:{notice}", None)
            return
        if not notice:
            notice = uuid.uuid4().hex
            states.setdefault(key, {"last": {}}).setdefault("review_notices", {})[person] = notice
        _ = states.setdefault("kept-handoff:" + notice, {"last": {}})
        accept_once_locked(states, "kept-handoff:" + notice)


def review_delay(states: KeyStates, notice: str) -> str:
    if notice and delay_notice_attempted(states.get("group-delay:" + notice, {"last": {}})):
        return "The retry deadline passed."
    return ""


@dataclass(frozen=True)
class StoppedReview:
    """The queue must settle the last copy in this mailbox."""
    mailbox: str


@dataclass(frozen=True)
class UnreadableReviewQueue:
    notice: str
    copies: int


def queue_rows_without_claims(path: Path) -> list[QueueRow]:
    """Read the rows without loading their delivery claims."""
    return _read_queue_rows(path, claims_needed=False)


def review_queue_entries(path: Path) -> Iterable[QueuedMessage]:
    for row in _read_queue_rows(path, claims_needed=False):
        if not isinstance(row, ReadableQueueRow):
            raise ValueError(f"Unreadable queue row in {path}")
        yield row.message


def review_row_matches(entry: QueuedMessage, key: str, person: str, mailbox: str, notice: str) -> bool:
    return entry.get("review_notice") == notice or (entry["key"] == key and (
        entry.get("review_recipient") == person or _saved_mailbox_key(entry) in (person, mailbox)
        or entry["to"] in (person, mailbox)))


def review_row_exists(key: str, person: str, mailbox: str, notice: str) -> bool:
    """The caller holds the key lock. Inactive rows still own the notice."""
    folder = STATE / "queue"
    for path in folder.iterdir() if folder.exists() else ():
        if path.suffix == ".jsonl" and any(review_row_matches(entry, key, person, mailbox, notice)
                                          for entry in review_queue_entries(path)):
            return True
    return False


def drained_review(state: KeyState, key: str, slot: str, wait: HandoffWait | None) -> bool:
    """Keep the drain result if it removed the row before the sender saved its wait."""
    notice = state.get("review_notices", {}).get(slot)
    if wait is HandoffWait.QUEUED and notice:
        with suppress(OSError, ValueError):
            return not review_row_exists(key, slot, slot, notice)
    return False


def record_worker_session(key: str, person: str, session: str) -> None:
    """Count a worker copy for the session that got it, so a new session of this worker gets its own copies."""
    try:
        with key_states(require_readable=True) as states:
            copies = states.setdefault(key, {"last": {}}).setdefault("worker_sessions", {}).setdefault(person, {})
            copies[session] = copies.get(session, 0) + 1
    except (OSError, ValueError) as error:
        # The worker can have the copy. A failed count must not lose the result of the send.
        print(f"{key} for {person}: the copy count is not saved: {error}", file=sys.stderr)


def continue_worker_copies(member: KeptMember, entries: list[QueuedMessage]) -> None:
    """Give each notice the copy count of the current worker session."""
    if not (isinstance(member, staff.StaffRow) and base_kind(member.kind) == "worker" and member.current_session):
        return
    session, owner = str(member.current_session), kept_owner(member)
    with key_states(require_readable=True) as states:
        for entry in entries:
            key, person = entry["key"], entry.get("review_recipient")
            if not key or not person or "review_notice" not in entry:
                continue
            attempt = states.get(kept_attempt_key(entry), {"last": {}}).get("delivery_copies", {})
            sessions = states.get(key, {"last": {}}).get("worker_sessions", {}).get(person)
            if sessions:
                states.setdefault(kept_attempt_key(entry), {"last": {}}).setdefault("delivery_copies", {})[owner] = sessions.get(session, 0)
            elif copies := attempt.get(owner, 0):
                # A row of an older sender has only the count of the queue.
                states.setdefault(key, {"last": {}}).setdefault("worker_sessions", {})[person] = {session: copies}


def retry_missed_review(key: str, address: str, mailbox: str, session: str, *,
                        retry_words: bool) -> str | RepeatPending | StoppedReview | UnreadableReviewQueue:
    """Check late receipts outside the lock. Only one send can release the failed group."""
    saved = read_key_states()
    prior = saved.get(key, {"last": {}})
    snapshot = prior.get("missed_reviews", {}).get(address)
    copies = prior.get("delivery_copies", {}).get(address, 0)
    notice_id = prior.get("review_notices", {}).get(address, "")
    attempt_key = "kept-attempt:" + notice_id
    attempt = saved.get(attempt_key, {"last": {}})
    counts = attempt.get("delivery_copies", {})
    receipts = saved_review_receipts(saved, key, address, attempt_key)
    arrived = bool(receipts) and review_arrived(receipts)
    stamp = prior["last"].get(address, "")
    queued = (notice_id and stamp and not snapshot and not copies and not address.startswith("peer:")
              and not mailbox.startswith("peer:") and accepted_wait(prior, address, stamp) is HandoffWait.QUEUED)
    if not queued and not snapshot and not arrived and not (copies and notice_id):
        if counts and max(counts.values()) >= delivery_copy_limit():
            return "Delivery copy limit reached."
        return review_delay(saved, notice_id)
    with key_states() as states:
        state = states.get(key)
        if state is None:
            return ""
        missed = state.get("missed_reviews", {}).get(address)
        if missed != snapshot:
            return RepeatPending(missed["reason"]) if missed else ""
        current = states.get(attempt_key, {"last": {}})
        if (state.get("review_notices", {}).get(address, "") != notice_id
                or state["last"].get(address, "") != stamp
                or saved_review_receipts(states, key, address, attempt_key) != receipts
                or current.get("delivery_copies", {}) != counts
                or state.get("delivery_copies", {}).get(address, 0) != copies):
            return review_delay(states, notice_id)
        if queued and arrived:
            # A lost row has no drain to remove its count after a late receipt.
            with suppress(OSError, ValueError):
                if not review_row_exists(key, address, mailbox, notice_id):
                    _ = states.pop(attempt_key, None)
        elif queued:
            delay = review_delay(states, notice_id)
            count = max(counts.values(), default=0)
            if (accepted_wait(state, address, stamp) is not HandoffWait.QUEUED
                    or state.get("batch_submission") or state.get("pause_acceptance")
                    or state.get("pending") or current.get("pending")):
                return delay
            deadline = current.get("kept_notice_at")
            if deadline is None:
                deadline = datetime.fromisoformat(stamp).timestamp() + conf.read("send").number("session_batch_minutes") * 60
            try:
                if review_row_exists(key, address, mailbox, notice_id):
                    return "Delivery copy limit reached." if count >= delivery_copy_limit() else delay
            except (OSError, ValueError):
                if now().timestamp() >= deadline:
                    return UnreadableReviewQueue(notice_id, count)
                return delay
            _ = states.setdefault(attempt_key, {"last": {}}).setdefault("kept_notice_at", deadline)
            detail = f"The queue row is missing. Notice {notice_id} has {count} copies."
            print(f"{key} for {address}: {detail}", file=sys.stderr)
            lost: LogEntry = {"time": now().isoformat(), "machine": machine(), "from": "send.py", "to": address, "key": key,
                              "summary": "", "text": "", "outcome": "kept", "detail": detail, "kept_event": "lost"}
            try:
                repeat_guard.append_jsonl(STATE / "log.jsonl", lost)
            except Exception as error:
                repeat_guard.warn(f"message accounting: {error}")
            if count >= delivery_copy_limit():
                return StoppedReview(mailbox)
        elif copies and notice_id:
            # A stopped direct send has no queue row to settle its claim.
            limit = delivery_copy_limit()
            finished = copies >= limit or arrived
            for slot, pending in pending_deliveries(state).items():
                claim = pending.get("postmaster")
                if (claim and claim["stage"] in ("direct-relay", "relaying")
                        and any(item.get("claim_id") == claim["entry_id"] for item in receipts)):
                    if not _owner_released(claim):
                        return ""
                    if finished:
                        mailbox = slot
                        _ = state.get("pending", {}).pop(slot, None)
                    else:
                        release_postmaster_claim(state, slot, pending)
                    break
            if not finished:
                return ""
            if not arrived:
                return StoppedReview(mailbox)
            stamp = state["last"].get(mailbox, now().isoformat())
            state["last"][address] = stamp
            _ = state.get("delivery_copies", {}).pop(address, None)
            _ = states.pop(attempt_key, None)
        elif missed:
            mailbox = missed["mailbox"]
            stamp = missed["queued_at"]
            sessions = state.get("worker_sessions", {}).get(address, {})
            known = {item["session"] for item in receipts}.union(sessions)
            new_group = retry_words or bool(session and known and session not in known)
            if not arrived and not new_group and sessions.get(session, 0) >= delivery_copy_limit():
                return RepeatPending(missed["reason"])
            if arrived or new_group and not missed.get("copies_exhausted"):
                _ = states.pop(attempt_key, None)
            if missed.get("copies_exhausted") and not arrived:
                if not new_group:
                    return RepeatPending(missed["reason"])
                if state["last"].get(address, stamp) != stamp:
                    return RepeatPending(missed["reason"])
                notice = state.get("review_notices", {}).pop(address, "")
                if notice:
                    _ = states.pop("kept-attempt:" + notice, None)
                    _ = states.pop("group-delay:" + notice, None)
            _ = state.get("missed_reviews", {}).pop(address, None)
            if retry_words:
                _ = state.get("worker_sessions", {}).pop(address, None)
        if arrived:
            if notice_id:
                _ = states.pop("group-delay:" + notice_id, None)
            _ = state.get("review_receipts", {}).pop(address, None)
            _ = state.get("worker_sessions", {}).pop(address, None)
        elif receipts and not queued:
            state.setdefault("review_receipts", {})[address] = receipts
        for slot in {address, mailbox}:
            if state["last"].get(slot) == stamp:
                if not arrived:
                    del state["last"][slot]
                save_key_handoff(state, slot, stamp, None)
                _ = state.get("delivery_copies", {}).pop(slot, None)
        _ = clear_review_claim(state, mailbox, receipts)
        return missed["reason"] if missed and not arrived else ""


def settle_queue_waits_locked(entries: Iterable[QueuedMessage], owner: staff.StaffRow | None, *,
                              wait: HandoffWait | None = None, resume_key: str = "",
                              held: Iterable[review_hold.PauseHeldMessage] = (),
                              not_arrived: str = "", copies_exhausted: bool = False) -> None:
    keyed = tuple(entry for entry in entries if (key := entry["key"])
                  and (entry.get("kept_after_busy") or entry.get("review_recipient") or key.startswith("review:")
                       or (resume_key and key.startswith("producer-batch:"))))
    if not keyed:
        return
    states = read_key_states(require_readable=True)
    changed = False
    receipts = {item.message.key: item.receipt for item in held}
    for entry in keyed:
        key = entry["key"]
        assert key is not None
        if window_notice(entry):
            # The window index already covers repeats. No sender waits on this unique key.
            if states.pop(key, None) is not None:
                changed = True
            continue
        if wait is HandoffWait.RESUME and resume_key and key.startswith("producer-batch:"):
            resume = states.setdefault(resume_key, {"last": {}})
            batches = resume.setdefault("paused_batches", [])
            if key in receipts and resume.get("paused_receipts", {}).get(key) != receipts[key]:
                resume.setdefault("paused_receipts", {})[key] = receipts[key]
                changed = True
            if key not in batches:
                batches.append(key)
                changed = True
        state = states.get(key)
        if state is not None and state.pop("kept_receipts", None) is not None:
            changed = True
        if entry.get("kept_after_busy"):
            address = _saved_mailbox_key(entry)
            state = states.setdefault(key, {"last": {}})
            if address not in state["last"]:
                state["last"][address] = entry["time"]
                save_key_handoff(state, address, entry["time"], wait, text_hash(entry["text"]), resume_key=resume_key)
                changed = True
        elif state is None:
            continue
        if "review_notice" in entry and "review_recipient" in entry:
            person = entry["review_recipient"]
            if state["last"].get(person, entry["time"]) == entry["time"]:
                mailbox = _saved_mailbox_key(entry)
                attempt = states.get(kept_attempt_key(entry), {"last": {}})
                if clear_review_claim(state, mailbox, attempt.get("kept_receipts", [])):
                    changed = True
                earlier = state.get("review_receipts", {}).pop(person, [])
                if earlier:
                    changed = True
                if not_arrived:
                    state.setdefault("missed_reviews", {})[person] = MissedReview(
                        reason=one_line(not_arrived), copies_exhausted=copies_exhausted,
                        receipts=earlier + attempt.get("kept_receipts", []), queued_at=entry["time"], mailbox=mailbox)
                    changed = True
                    # Keep the wait until a retry or a late drain takes this copy.
                    continue
                if states.pop("group-delay:" + entry["review_notice"], None) is not None:
                    changed = True
                if state.get("worker_sessions", {}).pop(person, None) is not None:
                    changed = True
                if state.get("missed_reviews", {}).pop(person, None) is not None:
                    changed = True
        addresses = {entry["to"], _saved_mailbox_key(entry), entry.get("review_recipient", "")}
        if owner is not None:
            addresses.update((owner.id, staff_queue_key(owner.id)))
        for address in addresses:
            if ((stamp := state["last"].get(address)) is not None and stamp == entry["time"]
                    and accepted_wait(state, address, stamp) is HandoffWait.QUEUED):
                save_key_handoff(state, address, stamp, wait, text_hash(entry["text"]), resume_key=resume_key)
                changed = True
    if changed:
        write_key_states(states)


def result_wait(result: Result) -> HandoffWait | None:
    if isinstance(result, (PauseHandoff, BatchHandoff, QueuedHandoff)):
        return result.wait
    if result.outcome == "queued":
        return HandoffWait.QUEUED
    if isinstance(result, RepeatGuardHeld):
        return HandoffWait.HELD
    return None


QUEUED_SLOTS: dict[tuple[str, str], str] = {}
"""The slot of each keyed copy that this process put in a queue. The key is the message key and the send time."""


def drained_copy(state: KeyState, key: str, at: str, wait: HandoffWait | None) -> bool:
    """Tell if a drain took the copy of this send before the sender saved its wait."""
    if wait is not HandoffWait.QUEUED or (slot := QUEUED_SLOTS.pop((key, at), None)) is None:
        return False
    last = state["last"].get(slot, "")
    return last >= at and accepted_wait(state, slot, last) is not HandoffWait.QUEUED


def record_acceptance(message: Message, at: datetime, *, push: PushIdentity | None = None,
                      wait: HandoffWait | None = None, resume_key: str = "") -> None:
    """Save an acceptance or a temporary repeat guard hold."""
    if message.key is not None:
        with key_states() as states:
            state = states.setdefault(message.key, {"last": {}})
            slot = message.to if push is None else migrate_push_slot(state, push)
            if drained_review(state, message.key, slot, wait):
                return
            if drained_copy(state, message.key, at.isoformat(), wait):
                state["last"][slot] = max(state["last"].get(slot, ""), at.isoformat())
                return
            state["last"][slot] = at.isoformat()
            save_key_handoff(state, slot, at.isoformat(), wait, text_hash(message.text) if wait else "", resume_key=resume_key)


def record_released_acceptances(held: tuple[review_hold.ReviewMessage, ...], fallback_recipient: str, at: float) -> None:
    review_hold.record_released_acceptances(held, fallback_recipient, at, directory=STATE)


@dataclass(frozen=True)
class ClaimGranted:
    """This attempt can deliver the message."""


@dataclass(frozen=True)
class RepeatAccepted:
    """An earlier attempt already accepted the message."""
    reason: str
    wait: HandoffWait | None = None

    def skipped(self, *, review_delivery: bool = False) -> Result:
        if self.wait is HandoffWait.HELD and review_delivery:
            return RepeatGuardHeld("held", self.reason)
        return forwarded_handoff("skipped", self.reason, self.wait, NO_FAILED_PUSH, "")


@dataclass(frozen=True)
class RepeatPending:
    """An earlier attempt has not confirmed acceptance."""
    reason: str


class RepeatCodexPanePending(RepeatPending):
    """The previous prompt may already be in the Codex pane."""


CODEX_PANE_UNCONFIRMED = "Codex pane delivery is unconfirmed"


def codex_pane_unconfirmed(pending: dict[str, PendingDelivery], addresses: tuple[str, ...],
                           at: datetime, repeat: timedelta | None) -> bool:
    for address, attempt in pending.items():
        if not attempt.get("codex_pane_unconfirmed"):
            continue
        if address not in addresses and attempt.get("codex_pane_logical_recipient") not in addresses:
            continue
        if "codex_pane_expires_at" in attempt:
            expires = attempt["codex_pane_expires_at"]
            if expires is None or at < datetime.fromisoformat(expires):
                return True
        elif attempt.get("once_per_key") or repeat is None or at < datetime.fromisoformat(attempt["started"]) + repeat:
            return True
    return False


def pending_deliveries(state: KeyState, *, include_failed: bool = True) -> dict[str, PendingDelivery]:
    """Key checks need failed markers to distinguish a claim timestamp from acceptance."""
    attempts: dict[str, PendingDelivery] = {}
    for recipient, mark in state.get("pending", {}).items():
        if isinstance(mark, str):
            mark = PendingDelivery(started=mark, limit_seconds=delivery_timeout())
        claim = mark.get("postmaster")
        if not include_failed and claim and claim["stage"] == "resolved" and claim["outcome"] == "failed":
            continue
        attempts[recipient] = mark
    return attempts


class KeptReceipt(Enum):
    UNUSED = "unused"
    PENDING = "pending"
    FAILED = "failed"
    ACCEPTED = "accepted"


class AcceptedReceipt(str):
    """The recipient accepted the message, but its sender does not have the arrival warning yet."""


def arrival_unsaved(entry: QueuedMessage, states: Mapping[str, KeyState]) -> bool:
    """Keep the row until its sender, the duty holder or the archive has the arrival warning."""
    receipt = entry.get("kept_receipt")
    return receipt is not None and "arrival" in states.get(receipt, {"last": {}})


def arrival_unsaved_locked(entry: QueuedMessage) -> bool:
    return "kept_receipt" in entry and arrival_unsaved(entry, read_key_states())


def kept_receipt_status(state: KeyState | None) -> KeptReceipt:
    """Replace a receipt only when all its attempts failed."""
    if state is None:
        return KeptReceipt.UNUSED
    if state.get("once_accepted") or state.get("once_confirmed"):
        return KeptReceipt.ACCEPTED
    attempts = pending_deliveries(state, include_failed=False)
    for attempt in attempts.values():
        claim = attempt.get("postmaster")
        if claim and claim["stage"] == "resolved" and claim["outcome"] in ("delivered", "queued"):
            return KeptReceipt.ACCEPTED
    if attempts:
        return KeptReceipt.PENDING
    return KeptReceipt.FAILED if state.get("pending") else KeptReceipt.UNUSED


def release_postmaster_claim(state: KeyState, recipient: str, pending: PendingDelivery) -> None:
    """Remove the reservation without removing an older accepted timestamp."""
    _ = state.get("pending", {}).pop(recipient, None)
    if state["last"].get(recipient) == pending["started"]:
        if "accepted_before" in pending:
            state["last"][recipient] = pending["accepted_before"]
        else:
            _ = state["last"].pop(recipient, None)


class RepeatUnconfirmed(RepeatPending):
    """Publication can have happened even when its evidence no longer exists."""


class ProducerScanIncomplete(RepeatPending):
    """A partial transcript cannot prove a miss."""


class ProducerScanMiss(RepeatPending):
    """The completed checks found no receipt for the current attempts."""


class ProducerCopyLimit(RepeatPending):
    """The producer received no confirmed copy at the limit."""


class RelayTriesExhausted(RepeatPending):
    """The saved relay claim blocks all further sends."""


REPEAT_KEPT = "The recipient queue has the message because the earlier attempt has no receipt."
RUN_RESULT = "Detached run result."
WORKER_UNCONFIRMED = "The worker prompt has no receipt."
RELAY_FAILED = "The relay exhausted its delivery attempts without a receipt. Delivery failed."


def count_unconfirmed_relay(pending: PendingDelivery, *, review_delivery: bool, first: bool = False) -> bool:
    """Count the original send and subsequent receipt checks under the key lock."""
    tries = 1 if first else pending.get("relay_tries", 1) + 1
    pending["relay_tries"] = tries
    limit = (conf.read("review_links").whole("delivery_tries") if review_delivery
             else 1 + conf.read("detached_runs").whole("result_push_retries"))
    if tries < limit:
        return False
    claim = pending.get("postmaster")
    assert claim is not None
    pending["postmaster"] = ResolvedPostmaster(stage="resolved", outcome="failed", entry_id=claim["entry_id"],
        owner_pid=claim["owner_pid"], owner_start=claim["owner_start"])
    pending["relay_failed"] = True
    return True


class BatchSubmissionUnconfirmed(RepeatUnconfirmed):
    """The batch owner stopped after submission started."""


class DirectorRelayLimitReached(BatchSubmissionUnconfirmed):
    """The next release can retry the reserved group."""


DIRECTOR_RELAY_EXPIRED = "The transcript did not confirm delivery. The group remains reserved for retry."


def start_batch_submission(state: KeyState, pid: int, started: str) -> None:
    attempt = state.get("batch_submission")
    if attempt is None or attempt["stage"] != "prepared":
        raise ValueError("the batch has no prepared submission")
    state["batch_submission"] = SubmittingBatch(stage="submitting", owner_pid=pid, owner_start=started)


def mark_batch_submitting(key: str, codex: CodexBatchReceiptTarget | None = None) -> None:
    pid = os.getpid()
    owner = owner_start(pid)
    if not isinstance(owner, process_start.Started):
        raise ValueError("the batch owner lifetime is unknown")
    with key_states(require_readable=True) as states:
        state = states.setdefault(key, {"last": {}}) if codex is not None else states[key]
        if codex is not None:
            _ = state.pop("codex_batch_queue", None)
            _ = state.pop("codex_batch_pane", None)
            if "codex_batch_queue" in codex:
                state["codex_batch_queue"] = codex["codex_batch_queue"]
            if "codex_batch_pane" in codex:
                state["codex_batch_pane"] = codex["codex_batch_pane"]
            state["batch_submission"] = PreparedBatchSubmission(stage="prepared")
        start_batch_submission(state, pid, owner.start)


def batch_submission_started(key: str) -> bool:
    """Tell whether the batch reached its final transport write."""
    attempt = read_key_states().get(key, {"last": {}}).get("batch_submission")
    return attempt is not None and attempt["stage"] == "submitting"


def retry_batch_submission(key: str) -> None:
    """Allow retry after a definite refusal."""
    with key_states(require_readable=True) as states:
        states[key]["batch_submission"] = PreparedBatchSubmission(stage="prepared")


def refuse_codex_batch_submission(key: str) -> None:
    """Remove the latest target only if this attempt reached the write boundary."""
    with key_states(require_readable=True) as states:
        state = states.get(key, {"last": {}})
        attempt = state.get("batch_submission")
        if attempt is not None and attempt["stage"] == "submitting":
            _ = state.pop("codex_batch_queue", None)
            _ = state.pop("codex_batch_pane", None)
            state["batch_submission"] = PreparedBatchSubmission(stage="prepared")


def resolve_postmaster_claim(states: KeyStates, key: str, recipient: str,
                             reservation: PostmasterReservation,
                             outcome: Literal["delivered", "queued", "failed", "expired", "withdrawn"]) -> ResolvedPostmaster:
    """Persist the definite result before completing or releasing the reservation."""
    resolved = ResolvedPostmaster(stage="resolved", entry_id=reservation["entry_id"],
        owner_pid=reservation["owner_pid"], owner_start=reservation["owner_start"], outcome=outcome)
    marker = pending_deliveries(states[key])[recipient]
    marker["postmaster"] = resolved
    write_key_states(states)
    return resolved


def transcript_relay_envelope(content: str) -> re.Match[str] | None:
    """Claude adds a peer notice around the wire envelope in the transcript."""
    prefix = "Another Claude session sent a message:\n"
    if content.startswith(prefix):
        return CLAUDE_RELAY_ENVELOPE.match(content, len(prefix))
    return CLAUDE_RELAY_ENVELOPE.fullmatch(content)


def relay_transcript_offsets(session: str) -> dict[str, int]:
    """Save the byte size of each plain transcript before the relay writes."""
    offsets: dict[str, int] = {}
    with suppress(OSError, ValueError, RuntimeError):
        for source in sessions.transcript_locations(session):
            with suppress(OSError, ValueError):
                if source.suffix != ".zst":
                    status = source.stat()
                    if S_ISREG(status.st_mode):
                        offsets[f"{status.st_dev}:{status.st_ino}"] = status.st_size
    return offsets


# Record times in a transcript are not exactly in order.
RELAY_TIME_MARGIN_SECONDS = 300


def relay_scan_offset(offsets: dict[str, int] | None, stream: BinaryIO, started: str = "") -> int:
    """Without a usable saved offset, start near the start time of the attempt, or at zero if it is unknown."""
    if offsets:
        status = os.fstat(stream.fileno())
        offset = offsets.get(f"{status.st_dev}:{status.st_ino}", -1)
        if 0 <= offset <= status.st_size:
            return offset
    if not started:
        return 0
    return transcript_time_offset(stream, datetime.fromisoformat(started).timestamp() - RELAY_TIME_MARGIN_SECONDS)


def transcript_time_offset(stream: BinaryIO, start: float) -> int:
    """Find a line after a record that is older than the start time. Return zero if there is no such record."""
    from scripts.herdr.worker_panes import TRANSCRIPT_TAIL_CHUNK

    try:
        low, high = 0, os.fstat(stream.fileno()).st_size
        while high - low > TRANSCRIPT_TAIL_CHUNK:
            middle = (low + high) // 2
            _ = stream.seek(middle)
            _ = stream.readline()
            at = None
            while at is None and stream.tell() < high and (line := stream.readline()):
                operation_deadline.check()
                at = transcript_record_time(line)
            if at is not None and at < start:
                low = stream.tell()
            else:
                high = middle
    except TimeoutError:
        raise
    except OSError:
        return 0
    return low


def transcript_record_time(line: bytes) -> float | None:
    from scripts.production import worker_admission

    record = worker_admission.transcript_record(line)
    stamp = record.get("timestamp") if isinstance(record, dict) else None
    try:
        return datetime.fromisoformat(stamp).timestamp() if isinstance(stamp, str) else None
    except (ValueError, OverflowError):
        return None


def unique_old_receipt(receipt: RelayTranscriptReceipt, timestamp: datetime, body_sha256: str) -> bool:
    """Keep the ambiguity on each receipt after the first retry leaves the queue."""
    if receipt.get("ambiguous"):
        return False

    def matches(other: RelayTranscriptReceipt | None) -> bool:
        return (other is not None and not other.get("delivery_id") and other["session"] == receipt["session"]
                and other.get("body_sha256") == body_sha256
                and ("sent_at" not in other or datetime.fromisoformat(other["sent_at"]) < timestamp))

    def matching(state: KeyState) -> list[RelayTranscriptReceipt]:
        return [saved for attempt in pending_deliveries(state).values()
                if (claim := attempt.get("postmaster")) and claim["stage"] == "relay-unconfirmed"
                and (saved := claim.get("transcript_receipt")) is not None and matches(saved)]

    with locked():
        states = read_key_states(require_readable=True)
        claims: list[RelayTranscriptReceipt] = []
        for key, record in review_hold.scan_records(states):
            if matching(record):
                claims.extend(matching(states[key]))
        queues: dict[Path, list[QueueRow]] = {}
        count = len(claims)
        for path in (STATE / "queue").glob("*.jsonl"):
            rows = _read_queue_rows(path)
            for index, row in enumerate(rows):
                if not isinstance(row, ReadableQueueRow):
                    continue
                initial = row.message.get("initial_receipt")
                if initial is not None and matches(initial):
                    count += 1
                    initial["ambiguous"] = True
                    rows[index] = _new_queue_row(row.message)
                    queues[path] = rows
        if count < 2:
            return True
        for saved in claims:
            saved["ambiguous"] = True
        if claims:
            write_key_states(states)
        for path, rows in queues.items():
            _rewrite_queue(path, rows)
        return False


class InputRecord(Enum):
    QUEUED = "the text waits in the input of the session"
    TAKEN = "the session takes the text from its input during a turn"
    REMOVED = "the text left the input, but the session did not take it"
    ARRIVED = "the conversation has the text"


def input_record(record: Mapping[str, object]) -> tuple[InputRecord, list[str]] | None:
    """Read each form in which Claude Code saves a text that a session received."""
    match record:
        case {"type": "queue-operation", "operation": "enqueue", "content": str(content)}:
            form = InputRecord.QUEUED
        case {"type": "queue-operation", "operation": "remove", "reason": "absorbed_mid_turn", "content": content}:
            form = InputRecord.TAKEN
        case {"type": "queue-operation", "operation": "remove" | "popAll", "content": content}:
            form = InputRecord.REMOVED
        case {"type": "attachment", "attachment": {"type": "queued_command", "prompt": object() as content}}:
            form = InputRecord.ARRIVED
        case {"type": "user", "message": {"content": object() as content}}:
            form = InputRecord.ARRIVED
        case _:
            return None
    return form, ([content] if isinstance(content, str) else
                  [as_str(as_dict(block).get("text")) for block in as_list(content)])


def relay_envelope_bodies(texts: list[str]) -> list[str]:
    return [envelope[1] for text in texts if (envelope := transcript_relay_envelope(text))]


def relay_envelope_body(record: dict[str, object]) -> str:
    found = input_record(record)
    return next(iter(relay_envelope_bodies(found[1])), "") if found and found[0] is InputRecord.ARRIVED else ""


def received_lines(record: dict[str, object]) -> list[str]:
    """Return the lines of a user message. A session can also take a peer message during a turn."""
    from scripts.production import worker_admission

    match record:
        case {"type": "attachment", "attachment": {"origin": {"kind": "peer"}}}:
            found = input_record(record)
            return [line for text in found[1] for line in text.splitlines()] if found else []
        case _:
            entry = worker_admission.transcript_entry(record, set(), include_meta_user=True)
            return entry.splitlines()[1:] if entry.startswith("user:\n") else []


def matches_relay_body(receipt: RelayTranscriptReceipt, body: str, digest: str) -> bool:
    if digest != receipt.get("body_sha256"):
        return False
    if "delivery_id" not in receipt:
        return True
    tag = receipt["delivery_id"]
    return f" · Delivery ID: {tag}" in body or body.endswith(f"\nBatch receipt: {tag}")


def relay_body_received(receipts: list[RelayTranscriptReceipt], sources: list[Path]) -> bool | None:
    """Return None if a copy waits in the input, or if no complete read of a file shows that there is no copy."""
    from scripts.herdr.worker_panes import reverse_transcript_lines
    from scripts.production import worker_admission

    candidates = [(datetime.fromisoformat(item["sent_at"]), item) for item in receipts if "sent_at" in item]
    start = min(at for at, _ in candidates)
    unknown = not sources
    for source in sources:
        if source.suffix == ".zst":
            unknown = True
            continue
        removed: list[RelayTranscriptReceipt] = []
        with source.open("rb") as stream:
            for _, line in reverse_transcript_lines(stream, raw=True):
                operation_deadline.check()
                record = worker_admission.transcript_record(line)
                if not isinstance(record, dict):
                    continue
                try:
                    timestamp = datetime.fromisoformat(as_str(record.get("timestamp")))
                    if timestamp <= start:
                        if record.get("type") == "attachment":
                            # An attachment has the time when its text entered the input.
                            continue
                        break
                except (TypeError, ValueError):
                    continue
                found = input_record(record)
                if found is None:
                    continue
                form, texts = found
                for body in relay_envelope_bodies(texts):
                    digest = text_hash(body)
                    for at, receipt in candidates:
                        if timestamp <= at or not matches_relay_body(receipt, body, digest):
                            continue
                        if form is InputRecord.ARRIVED:
                            if "delivery_id" in receipt or unique_old_receipt(receipt, timestamp, digest):
                                return True
                        elif form is InputRecord.REMOVED:
                            removed.append(receipt)
                        elif receipt not in removed:
                            unknown = True
    return None if unknown else False


def relay_transcript_received(receipt: RelayTranscriptReceipt, *, producer: bool = False,
                              handoff: bool = False) -> bool | None:
    """Only a result handoff keeps the unknown state of a copy that is not in the conversation yet."""
    from scripts.production import worker_admission

    try:
        operation_deadline.check()
        complete = True
        sources = sessions.transcript_locations(receipt["session"])
        if "body_sha256" in receipt:
            received = relay_body_received([receipt], sources) if "sent_at" in receipt else False
            return received if handoff else bool(received)
        for source in sources:
            operation_deadline.check()
            timeout = operation_deadline.remaining()
            with transcripts.open_transcript(source, decode_timeout=None if timeout == math.inf else timeout) as stream:
                started = "" if source.suffix == ".zst" else receipt.get("sent_at", "")
                offset = relay_scan_offset(receipt.get("offsets"), stream, started)
                boundary = (worker_admission.TranscriptRecordBoundary.COMPLETE_LINES_WITH_TAIL if producer
                            else worker_admission.TranscriptRecordBoundary.ALL_RECORDS)
                for record in worker_admission.transcript_stream_records(stream, offset=offset, boundary=boundary):
                    operation_deadline.check()
                    if isinstance(record, worker_admission.TornTranscriptRecord):
                        if not producer or isinstance(record, worker_admission.IncompleteTranscriptTail):
                            complete = False
                        continue
                    if receipt["text"] in received_lines(record):
                        return True
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return False if sources and complete else None


def relay_body_receipt(message: Message, session: str, sent_at: str) -> RelayTranscriptReceipt:
    body = _encode_claude_relay_body(agent_text(message, via_relay=True))
    receipt = RelayTranscriptReceipt(session=session, text="", sent_at=sent_at, body_sha256=hashlib.sha256(body.encode()).hexdigest())
    if message.delivery_id:
        receipt["delivery_id"] = message.delivery_id
    return receipt


def relay_recovery_receipt(message: Message, options: Options, result: Result, sent_at: str
                           ) -> RelayTranscriptReceipt | None:
    attempt = message.claude_attempt
    if (isinstance(result, UncertainRelayDelivery) and message.key is not None
            and (options.kept_entry is not None or message.key.startswith("worker-completion:"))
            and isinstance(attempt, ClaudeDeliveryAttempt) and not isinstance(attempt.recipient, RelayProcessRecipient)):
        receipt = relay_body_receipt(message, conversation_recipient(attempt.recipient).conversation, sent_at)
        return receipt
    return None


def receipt_scan_expired(started: str) -> bool:
    limit = conf.read("send").value("receipt_scan_max_seconds", conf.positive_whole, default=300)
    return now().timestamp() >= datetime.fromisoformat(started).timestamp() + limit


def scan_kept_receipt(receipt: RelayTranscriptReceipt, started: str) -> bool | None:
    if receipt_scan_expired(started):
        return False
    # Reserve time for claim recovery and submission.
    with operation_deadline.within(shared_deadline(math.inf, 3)):
        return relay_transcript_received(receipt)


def handoff_arrived(state: KeyState, address: str, key: str, text: str) -> bool:
    """Queue acceptance alone does not prove that the director received the copy."""
    return state.get("director_proof") == peer_result_proof(address, key, text)


def save_handoff_arrival(state: KeyState, address: str, message: Message) -> None:
    """Keep the proof on the handoff key. The source row can miss its own update."""
    context = message.result_context
    if message.key is not None and isinstance(context, dict) and context["role"] == "handoff":
        state["director_proof"] = peer_result_proof(address, message.key, message.text)


def record_sent(key: str, address: str, text: Callable[[], str], context: DeliveryContext) -> None:
    """Save the acceptance of a key. Only a director handoff reads the text, for the proof in the same write."""
    if not isinstance(context, dict) or context["role"] != "handoff":
        record_once(key)
        return
    proof = peer_result_proof(address, key, text())
    with key_states(require_readable=review_hold.PauseFiles.for_key(key) is not None) as states:
        states.setdefault(key, {"last": {}})["director_proof"] = proof
        record_once_locked((key,), states=states)


def closed_result_proof(key: str) -> str:
    """The proof names no director and no text, because a later handoff can have another heading."""
    return peer_result_proof("", key, "")


def unknown_result_proof(key: str) -> str:
    """The tries for a written copy ended, but no check proved its arrival."""
    return peer_result_proof("", key, "unknown")


def result_closed(states: Mapping[str, KeyState], key: str) -> bool:
    """The unit has the result, so no copy goes to its director."""
    if not key.startswith(RESULT_HANDOFF):
        return False
    key = result_handoff_key(key)
    return states.get(key, {"last": {}}).get("director_proof") == closed_result_proof(key)


def close_unit_result_locked(result: QueuedMessage) -> None:
    """Stop a waiting director copy before the result of a unit leaves its queue."""
    if result.get("director_delivery") == "pending":
        key = RESULT_HANDOFF + required_kept_id(result)
        states = read_key_states(require_readable=True)
        states.setdefault(key, {"last": {}})["director_proof"] = closed_result_proof(key)
        write_key_states(states)


def relay_unproved(attempt: PendingDelivery) -> bool:
    """The relay wrote the copy. No complete check proved its arrival or its loss."""
    claim = attempt.get("postmaster")
    return claim is not None and (claim["stage"] == "relay-unconfirmed" or "relay_failed" in attempt)


def handoff_unproved(state: KeyState, address: str, text: str) -> str:
    """Return the start time of a written copy without a proof."""
    attempt = pending_deliveries(state).get(address)
    return attempt["started"] if (attempt is not None and relay_unproved(attempt)
                                  and attempt.get("text_hash", text_hash(text)) == text_hash(text)) else ""


def recover_relay_body(message: Message, stable: StableRecipient, addresses: tuple[str, ...], timeout: float, *,
                       retry_kept: bool = False, batch_key: str | None = None) -> bool:
    """Retry a kept copy on an unreadable transcript if the previous owner released its claim.

    A director handoff keeps its claim until a complete check proves the arrival or the loss.
    """
    key = message.key
    if key is None:
        return False
    result_handoff = isinstance(message.result_context, dict) and message.result_context["role"] == "handoff"
    saved_state = read_key_states(require_readable=result_handoff).get(key, {"last": {}})
    if result_handoff and any(handoff_arrived(saved_state, address, key, message.text) for address in addresses):
        return True
    pending = pending_deliveries(saved_state)
    with operation_deadline.within(time.monotonic() + timeout):
        for address in addresses:
            attempt = pending.get(address)
            if result_handoff and attempt and "text_hash" in attempt and attempt["text_hash"] != text_hash(message.text):
                continue
            reservation = attempt.get("postmaster") if attempt is not None else None
            if reservation is not None and reservation["stage"] == "resolved" and reservation["outcome"] == "delivered":
                if batch_key and batch_key.startswith("producer-batch:"):
                    review_hold.batch_event(STATE, batch_key, "relay", address, entry_id=reservation["entry_id"])
                return True
            if attempt is None or reservation is None or not (
                    reservation["stage"] == "relay-unconfirmed" or result_handoff and relay_unproved(attempt)):
                continue
            receipt = reservation.get("transcript_receipt") if reservation["stage"] == "relay-unconfirmed" else None
            if receipt is None and (isinstance(message.result_context, dict) or key.startswith("worker-completion:")):
                target = attempt.get("recipient")
                session = (target["conversation"] if target is not None and target["kind"] != "relay-process"
                           else address.removeprefix(SESSION_PREFIX) if address.startswith(SESSION_PREFIX) else "")
                if session:
                    previous = replace(message, delivery_id=reservation["entry_id"],
                                       sent_header=sent_line(datetime.fromisoformat(attempt["started"])))
                    receipt = relay_body_receipt(previous, session, attempt["started"])
            elif receipt is not None and "sent_at" not in receipt:
                receipt = receipt.copy()
                receipt["sent_at"] = attempt["started"]
            if receipt is None or "body_sha256" not in receipt:
                continue
            if retry_kept and not result_handoff:
                received = scan_kept_receipt(receipt, attempt["started"])
            else:
                received = relay_transcript_received(receipt, handoff=result_handoff)
            if received is None and result_handoff:
                continue
            if not received and not (retry_kept and (_owns_attempt(reservation) or _owner_released(reservation))):
                continue
            with locked():
                states = read_key_states(require_readable=True)
                state = states.get(key, {"last": {}})
                if pending_deliveries(state).get(address) != attempt:
                    continue
                if not received:
                    if batch_key and batch_key.startswith("producer-batch:"):
                        batch = states.setdefault(batch_key, {"last": {}})
                        earlier = batch.setdefault("kept_receipts", [])
                        if receipt not in earlier and len(earlier) < delivery_copy_limit() - 1:
                            earlier.append(receipt)
                    # The mailbox lock excludes another drain.
                    release_postmaster_claim(state, address, attempt)
                    write_key_states(states)
                    continue
                for slot in (address, stable.value):
                    last = state["last"].get(slot)
                    if last is None or last <= attempt["started"]:
                        state["last"][slot] = attempt["started"]
                        save_key_handoff(state, slot, attempt["started"], None)
                if attempt.get("once_per_key"):
                    accept_once_locked(states, key)
                save_handoff_arrival(state, address, message)
                _ = resolve_postmaster_claim(states, key, address, reservation, "delivered")
                if batch_key and batch_key.startswith("producer-batch:"):
                    review_hold.batch_event(STATE, batch_key, "relay", receipt["session"],
                                            entry_id=receipt.get("delivery_id") or reservation["entry_id"])
                return True
    return False


def scan_fallback_transcripts(receipt: RelayTranscriptReceipt, offsets: dict[str, RelayTranscriptCursor]) -> bool:
    """Resume at the last complete line checked in each transcript."""
    from scripts.production import worker_admission

    try:
        operation_deadline.check()
        sources = sessions.transcript_locations(receipt["session"])
    except (OSError, ValueError):
        return False
    for source in sources:
        try:
            operation_deadline.check()
            path = transcripts.transcript_source(source)
            compressed = path.suffix == ".zst"
            if compressed:
                status = path.stat()
                file = f"{status.st_dev}:{status.st_ino}:{status.st_size}:{status.st_mtime_ns}"
            else:
                file = file_lock.device_key(path)
            address = str(source)
            cursor = offsets.get(address)
            if cursor is not None and cursor["file"] != file:
                cursor = None
            if compressed and cursor is not None and cursor.get("done"):
                continue
            timeout = operation_deadline.remaining()
            with transcripts.open_transcript(path, decode_timeout=None if timeout == math.inf else timeout) as stream:
                size = os.fstat(stream.fileno()).st_size
                offset = cursor["offset"] if cursor is not None else relay_scan_offset(receipt.get("offsets"), stream)
                offset = offset if 0 <= offset <= size else 0

                def checkpoint(position: int) -> None:
                    offsets[address] = RelayTranscriptCursor(file=file, offset=position)
                    if not compressed or position < size:
                        operation_deadline.check()

                for record in worker_admission.transcript_stream_records(stream, offset=offset, checkpoint=checkpoint):
                    if isinstance(record, dict) and receipt["text"] in received_lines(record):
                        return True
            if compressed:
                offsets[address] = RelayTranscriptCursor(file=file, offset=size, done=True)
        except TimeoutError:
            break
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
    return False


@dataclass(frozen=True)
class PauseRelayTranscriptReceipt:
    session: str
    notice: str
    owner_pid: int
    owner_start: str

    def matches(self, record: dict[str, object]) -> bool:
        match record:
            case {"type": "attachment", "sessionId": str(session), "attachment": {
                "type": "queued_command", "commandMode": "prompt", "isMeta": True,
                "origin": {"kind": "peer", "name": "relay/shutdown", "body": str(body),
                           "verifiedPeerPid": int(pid), "verifiedPeerProcStart": str(started)},
            }}:
                return (session == self.session and pid == self.owner_pid and started == self.owner_start
                        and body.startswith(review_hold.PAUSE_CONTINUATION) and self.notice in body.splitlines())
            case _:
                return False


def _director_receipt_in_record(record: dict[str, object], text: str) -> bool:
    match record:
        case {"type": "attachment", "attachment": {
            "type": "queued_command", "commandMode": "prompt", "isMeta": True,
            "origin": {"kind": "peer", "body": str(body)},
        }}:
            return text in body.splitlines()
        case {"type": "user", "message": {"role": "user"}, "origin": {"kind": "peer"}}:
            from scripts.production import worker_admission

            entry = worker_admission.transcript_entry(record, set(), include_meta_user=True)
            return entry.startswith("user:\n") and text in entry.splitlines()
        case _:
            return False


class DirectorScanIncomplete(Enum):
    MISS = "the scan missed the receipt and could not read every record"


def director_relay_transcript_received(receipt: RelayTranscriptReceipt) -> bool | DirectorScanIncomplete | Exception:
    def matches(record: dict[str, object]) -> bool:
        return _director_receipt_in_record(record, receipt["text"])

    return _scan_relay_transcript(receipt["session"], matches, receipt.get("offsets"), receipt.get("sent_at", ""))


def _scan_relay_transcript(
    session: str, matches: Callable[[dict[str, object]], bool], offsets: dict[str, int] | None = None,
    started: str = "",
) -> bool | DirectorScanIncomplete | Exception:
    """Return a match, a miss with its completeness, or the first scan error."""
    from scripts.production import worker_admission

    first_error: Exception | None = None
    seen: set[Path] = set()
    matched = False
    incomplete = False
    try:
        operation_deadline.check()
        configs, first_error = transcripts.discover_claude_config_dirs(check_deadline=operation_deadline.check)
        for config in configs:
            operation_deadline.check()
            try:
                with closing(transcripts.claude_transcript_candidates(config, session)) as candidates:
                    for candidate in candidates:
                        for source in (candidate, candidate.with_suffix(".jsonl.zst")):
                            operation_deadline.check()
                            try:
                                resolved = Path(os.path.realpath(source, strict=True))
                            except FileNotFoundError:
                                continue
                            except (OSError, ValueError) as error:
                                first_error = first_error or error
                                continue
                            if resolved in seen:
                                continue
                            try:
                                if not S_ISREG(resolved.stat().st_mode):
                                    continue
                            except FileNotFoundError:
                                incomplete = True
                                continue
                            except OSError as error:
                                first_error = first_error or error
                                continue
                            seen.add(resolved)
                            timeout = operation_deadline.remaining()
                            try:
                                with ExitStack() as resources:
                                    try:
                                        stream = resources.enter_context(transcripts.open_transcript(
                                            resolved, decode_timeout=None if timeout == math.inf else timeout))
                                    except FileNotFoundError:
                                        incomplete = True
                                        continue
                                    offset = relay_scan_offset(
                                        offsets, stream, "" if resolved.suffix == ".zst" else started)
                                    for record in worker_admission.transcript_stream_records(stream, offset=offset):
                                        operation_deadline.check()
                                        if isinstance(record, dict) and matches(record):
                                            matched = True
                                            return True
                                        if isinstance(record, worker_admission.TornTranscriptRecord):
                                            incomplete = True
                            except (OSError, ValueError, subprocess.SubprocessError) as error:
                                if matched:
                                    return True
                                first_error = first_error or error
            except FileNotFoundError:
                continue
            except (OSError, ValueError) as error:
                if matched:
                    return True
                first_error = first_error or error
        operation_deadline.check()
    except OSError as error:
        first_error = first_error or error
    if first_error is not None:
        return first_error
    return DirectorScanIncomplete.MISS if incomplete else False


def recover_pause_relay(files: review_hold.PauseFiles) -> bool:
    """Record acceptance only when the saved relay and pause notice match."""
    key = files.continuation_key
    state = read_key_states().get(key, {"last": {}})
    if state.get("once_accepted") or state.get("once_confirmed") or not files.sealed_path.is_file():
        return False
    for address, attempt in pending_deliveries(state).items():
        claim = attempt.get("postmaster")
        target = attempt.get("recipient")
        if (claim is None or claim["stage"] != "relay-unconfirmed" or not attempt.get("once_per_key")
                or target is None or target["kind"] == "relay-process" or target["machine"] != machine()
                or address not in (f"session:{target['conversation']}", staff_queue_key(files.identity))
                or (target["kind"] == "staff" and target.get("staff_id") != files.identity)):
            continue
        proof = PauseRelayTranscriptReceipt(target["conversation"], f"{review_hold.PAUSE_FILE_NOTICE}{files.sealed_path}.",
                                            claim["owner_pid"], claim["owner_start"])
        with operation_deadline.within(time.monotonic() + delivery_timeout()):
            confirmed = _scan_relay_transcript(proof.session, proof.matches)
        if confirmed is True:
            with key_states(require_readable=True) as states:
                current = states.get(key, {"last": {}})
                if pending_deliveries(current).get(address) == attempt:
                    _ = resolve_postmaster_claim(states, key, address, claim, "delivered")
                    return isinstance(postmaster_claim(states, key, address), RepeatAccepted)
    return False


def relay_refusal_path(entry_id: str) -> Path:
    return STATE / ".relay-refusals" / entry_id


def recover_relay_refusal(states: KeyStates, key: str, recipient: str,
                          reservation: PostmasterReservation) -> bool:
    """Clear the matching claim when the final socket write never started."""
    entry_id = reservation["entry_id"]
    if re.fullmatch(r"[a-f0-9]{32}", entry_id) is None:
        return False
    path = relay_refusal_path(entry_id)
    try:
        refused = path.read_text(encoding="utf-8") == entry_id
    except (OSError, UnicodeError):
        return False
    if not refused:
        return False
    _ = states[key].pop("batch_submission", None)
    _ = resolve_postmaster_claim(states, key, recipient, reservation, "failed")
    with suppress(OSError):
        path.unlink(missing_ok=True)
    return True


def director_relay_seconds_left(pending: PendingDelivery) -> float:
    elapsed = (now() - datetime.fromisoformat(pending["started"])).total_seconds()
    return pending["limit_seconds"] - elapsed


def director_relay_limit_reached(pending: PendingDelivery) -> bool:
    return director_relay_seconds_left(pending) <= 0


def _only_prepared_relay(state: KeyState, reservation: PostmasterReservation) -> bool:
    """A refusal proves absence for the whole group only before its sole submission starts."""
    return (reservation["stage"] == "direct-relay-ready"
            and state.get("batch_submission") == {"stage": "prepared", "entry_id": reservation["entry_id"]}
            and len(pending_deliveries(state)) == 1)


def postmaster_claim(states: KeyStates, key: str, recipient: str, *,
                     review_delivery: bool = False,
                     receipt_query: bool = False,
                     director_batch: bool = False,
                     director_receipt_found: bool | None = None) -> ClaimGranted | RepeatAccepted | RepeatPending:
    """Advance only from the saved stage or a definite receipt."""
    state = states.get(key, {"last": {}})
    pending = pending_deliveries(state).get(recipient)
    if pending is None:
        return ClaimGranted()
    if "postmaster" not in pending:
        return ClaimGranted()
    if pending.get("relay_failed"):
        return RelayTriesExhausted(RELAY_FAILED)
    reservation = pending["postmaster"]
    accepted = reservation["stage"] == "resolved" and reservation["outcome"] in ("delivered", "queued")
    if (director_receipt_found is False and _only_prepared_relay(state, reservation)
            and recover_relay_refusal(states, key, recipient, reservation)):
        release_postmaster_claim(state, recipient, pending)
        return ClaimGranted()
    if director_receipt_found is not None and not accepted:
        if director_receipt_found:
            reservation = resolve_postmaster_claim(states, key, recipient, reservation, "delivered")
        else:
            # The limit belongs to this attempt. The batch still owns the messages.
            release_postmaster_claim(state, recipient, pending)
            _ = state.pop("batch_submission", None)
            return DirectorRelayLimitReached(DIRECTOR_RELAY_EXPIRED)
    if reservation["stage"] in ("direct-relay-ready", "relay-unconfirmed") and recover_relay_refusal(
            states, key, recipient, reservation):
        release_postmaster_claim(state, recipient, pending)
        return ClaimGranted()
    if (reservation["stage"] == "reserved" or reservation["stage"] == "direct-relay"
            or reservation["stage"] == "direct-relay-ready"):
        if _owner_released(reservation):
            if reservation["stage"] == "direct-relay" and pending.get("once_per_key"):
                return RepeatUnconfirmed(POSTMASTER_UNCONFIRMED)
            fallback = key.startswith(DIRECTOR_FALLBACK_PREFIX)
            if pending.get("once_per_key") and not fallback and (
                    reservation["stage"] != "direct-relay-ready" or not director_batch):
                state["once_delivery_interrupted"] = True
            release_postmaster_claim(state, recipient, pending)
            return ClaimGranted()
        return RepeatPending(POSTMASTER_UNCONFIRMED)
    if reservation["stage"] == "relaying" or reservation["stage"] == "relay-unconfirmed":
        owner_released = _owner_released(reservation)
        receipt = reservation.get("transcript_receipt") if reservation["stage"] == "relay-unconfirmed" else None
        batch_receipt = receipt if receipt is not None and "body_sha256" not in receipt else None
        if (reservation["stage"] == "relay-unconfirmed" and not receipt_query and not director_batch
                and "batch_submission" not in state and (owner_released or "relay_tries" in pending)
                and count_unconfirmed_relay(pending, review_delivery=review_delivery)):
            return RelayTriesExhausted(RELAY_FAILED)
        if not owner_released:
            return (RepeatUnconfirmed(POSTMASTER_UNCONFIRMED)
                    if review_delivery and reservation["stage"] == "relay-unconfirmed"
                    else RepeatPending(POSTMASTER_UNCONFIRMED))
        batch = state.get("batch_submission")
        if reservation["stage"] == "relay-unconfirmed" and (
                (batch is not None and batch["stage"] == "submitting") or batch_receipt is not None):
            return BatchSubmissionUnconfirmed(POSTMASTER_UNCONFIRMED)
        if reservation["stage"] == "relay-unconfirmed" and batch is not None and batch["stage"] == "prepared":
            release_postmaster_claim(state, recipient, pending)
            return ClaimGranted()
        target = pending.get("recipient")
        if reservation["stage"] == "relaying" and target is not None and target["kind"] == "relay-process":
            release_postmaster_claim(state, recipient, pending)
            return ClaimGranted()
        return RepeatUnconfirmed(POSTMASTER_UNCONFIRMED)
    if reservation["stage"] == "publishing":
        receipt = postmaster.receipt(STATE, reservation["entry_id"])
        if isinstance(receipt, postmaster.ResultPending):
            if postmaster.unpublished(STATE, reservation["entry_id"]):
                return RepeatUnconfirmed(POSTMASTER_UNCONFIRMED)
            return RepeatPending(POSTMASTER_UNCONFIRMED)
        target = pending.get("recipient")
        if target is not None and postmaster.receipt_has_recipient_fields(receipt) and (
                target["kind"] == "relay-process" or "generation" not in target
                or not postmaster.receipt_matches_recipient(receipt, target["conversation"],
                    target["generation"]["pid"], target["generation"]["started"])):
            return RepeatUnconfirmed(POSTMASTER_UNCONFIRMED)
        if (target is None and recipient.startswith("session:") and "session_id" in receipt
                and receipt["session_id"] != recipient[8:]):
            return RepeatUnconfirmed(POSTMASTER_UNCONFIRMED)
        if receipt["outcome"] == "abandoned":
            return RepeatUnconfirmed(POSTMASTER_UNCONFIRMED) if review_delivery else RepeatPending(POSTMASTER_UNCONFIRMED)
        reservation = resolve_postmaster_claim(states, key, recipient, reservation, receipt["outcome"])
    if reservation["outcome"] in ("delivered", "queued"):
        state["last"][recipient] = pending["started"]
        if pending.get("once_per_key"):
            accept_once_locked(states, key)
        detail = "delivery" if reservation["outcome"] == "delivered" else "queue acceptance"
        wait = HandoffWait.QUEUED if reservation["outcome"] == "queued" else None
        save_key_handoff(state, recipient, pending["started"], wait, pending.get("text_hash", ""))
        return RepeatAccepted(f"postmaster confirmed {detail} of entry {reservation['entry_id']}", wait)
    if reservation["outcome"] == "expired" and pending.get("once_per_key"):
        state["once_delivery_interrupted"] = True
    release_postmaster_claim(state, recipient, pending)
    return ClaimGranted()


def reserve_postmaster_claim(message: Message, at: datetime, limit: float,
                             entry_id: str = "") -> ClaimGranted | RepeatAccepted | RepeatPending:
    return _reserve_claude_delivery(message, at, limit, entry_id, direct_relay=False)


def _legacy_staff_reservation(key: str, recipient: StaffClaudeRecipient) -> ClaimGranted | RepeatAccepted | RepeatPending:
    """Resolve old claims under the current or original conversation of the staff member."""
    with key_states() as states:
        pending = pending_deliveries(states.get(key, {"last": {}}))
        for address in dict.fromkeys((recipient.current.address, f"session:{recipient.staff_id}")):
            marker = pending.get(address)
            if marker is None or "recipient" in marker or "postmaster" not in marker:
                continue
            result = postmaster_claim(states, key, address)
            if isinstance(result, RepeatUnconfirmed):
                return RepeatPending(result.reason)
            if not isinstance(result, ClaimGranted):
                return result
    return ClaimGranted()


def _reserve_claude_delivery(message: Message, at: datetime, limit: float, entry_id: str, *,
                             direct_relay: bool) -> ClaimGranted | RepeatAccepted | RepeatPending:
    """Persist the claim before postmaster publication or direct relay."""
    if message.key is None:
        return ClaimGranted()
    with key_states(require_readable=message.key.startswith(DIRECTOR_FALLBACK_PREFIX)) as states:
        state = states.get(message.key, {"last": {}})
        result = postmaster_claim(states, message.key, message.to, review_delivery=message.review_delivery)
        if isinstance(result, ClaimGranted) and entry_id:
            owner = owner_start(os.getpid())
            if not isinstance(owner, process_start.Started):
                return RepeatPending("postmaster owner lifetime is unknown; not yet accepted")
            states[message.key] = state
            previous = pending_deliveries(state).get(message.to)
            if previous is not None and state["last"].get(message.to) == previous["started"]:
                state["last"][message.to] = at.isoformat()
            else:
                _ = state["last"].setdefault(message.to, at.isoformat())
            owner_record = PostmasterOwner(entry_id=entry_id, owner_pid=os.getpid(), owner_start=owner.start)
            reservation: PostmasterReservation
            if direct_relay and message.once_per_key:
                reservation = DirectRelayReady(stage="direct-relay-ready", **owner_record)
            elif direct_relay:
                reservation = DirectRelayInProgress(stage="direct-relay", **owner_record)
            else:
                reservation = ReservedPostmaster(stage="reserved", **owner_record)
            attempt = PendingDelivery(started=at.isoformat(), limit_seconds=limit, postmaster=reservation,
                                      text_hash=text_hash(message.text))
            if message.once_per_key:
                attempt["once_per_key"] = True
            if message.review_batch:
                preparation = PreparedBatchSubmission(stage="prepared")
                if reservation["stage"] == "direct-relay-ready":
                    preparation["entry_id"] = entry_id
                state["batch_submission"] = preparation
            if isinstance(message.claude_attempt, ClaudeDeliveryAttempt):
                attempt["recipient"] = _attempt_record(message.claude_attempt)
            if previous is not None and "accepted_before" in previous:
                attempt["accepted_before"] = previous["accepted_before"]
            state.setdefault("pending", {})[message.to] = attempt
        return result


def publish_postmaster_entry(message: Message, entry_id: str, source: Path, target: Path, *,
                             selection: RecipientSelection, session: sessions.SessionRecord) -> bool:
    """Persist publishing before exposing the entry through replacement."""
    def recipient_allows_publication() -> bool:
        if not isinstance(selection, FixedStaffLookup):
            return True
        try:
            current = _current_staff_session(selection, postmaster.RegisteredClaudeRecipient(session))
        except BaseException:
            with suppress(OSError):
                source.unlink(missing_ok=True)
            raise
        return not isinstance(current, RecipientLookupFailed)

    if message.key is None:
        return recipient_allows_publication() and postmaster.publish_entry(source, target)
    with key_states() as states:
        marker = pending_deliveries(states.get(message.key, {"last": {}})).get(message.to)
        if marker is None or "postmaster" not in marker:
            raise ValueError("a later send took the key before publication")
        reservation = marker["postmaster"]
        if (reservation["stage"] != "reserved" or reservation["entry_id"] != entry_id
                or not _owns_attempt(reservation)):
            raise ValueError("a later send took the key before publication")
        publishing = PublishingPostmaster(stage="publishing", entry_id=entry_id,
            owner_pid=reservation["owner_pid"], owner_start=reservation["owner_start"])
        marker["postmaster"] = publishing
    # The role can change during lock acquisition. Check it after the claim and outside the lock.
    allowed = False
    try:
        allowed = recipient_allows_publication()
    finally:
        if not allowed:
            # No publication started. Restore this reservation for fallback or cancellation.
            with key_states() as states:
                current = pending_deliveries(states.get(message.key, {"last": {}})).get(message.to)
                if current is not None and current.get("postmaster") == publishing:
                    current["postmaster"] = reservation
    if not allowed:
        return False
    os.replace(source, target)
    return True


def cancel_unpublished_postmaster_claim(message: Message, entry_id: str) -> None:
    """Cancel a reservation when its setup fails before transport starts."""
    if message.key is None:
        return
    with key_states() as states:
        state = states.get(message.key, {"last": {}})
        marker = pending_deliveries(state).get(message.to)
        if marker is not None and "postmaster" in marker:
            reservation = marker["postmaster"]
            if (reservation["entry_id"] == entry_id and reservation["stage"] in (
                    "reserved", "direct-relay", "direct-relay-ready")
                    and _owns_attempt(reservation)):
                release_postmaster_claim(state, message.to, marker)


def mark_direct_relay_write(claim: DirectRelayClaim,
                            receipt: RelayTranscriptReceipt | NoRelayTranscriptReceipt =
                            NoRelayTranscriptReceipt.UNAVAILABLE,
                            start_write: Callable[[], unit_lookup.SocketUnavailable | None] = lambda: None,
                            *, finish_write: Callable[[], unit_lookup.SocketUnavailable | None] | None = None,
                            ) -> unit_lookup.SocketUnavailable | None:
    """Save the uncertain state before the final write."""
    def read_claim(states: KeyStates) -> tuple[KeyState, PendingDelivery] | None:
        state = states.get(claim.key, {"last": {}})
        marker = pending_deliveries(state).get(claim.recipient)
        if marker is not None and "postmaster" in marker:
            return state, marker
        return None

    def clear_incomplete_frame() -> None:
        """Save the refusal separately if the claim cannot change now."""
        deadline = worker_lifecycle.effective_deadline()
        remaining = max(0.0, deadline - time.monotonic()) if deadline != math.inf else 0.0
        try:
            with file_lock.exclusive_within(STATE / ".lock", remaining) as acquired:
                if acquired is not file_lock.LockResult.BUSY:
                    states = read_key_states(require_readable=True)
                    saved = read_claim(states)
                    if saved is not None:
                        state, marker = saved
                        if marker.get("postmaster") in (reservation, unconfirmed):
                            release_postmaster_claim(state, claim.recipient, marker)
                            _ = state.pop("batch_submission", None)
                            write_key_states(states)
                    return
        except (OSError, ValueError):
            pass
        write_atomic(relay_refusal_path(claim.entry_id), claim.entry_id, new_file_mode=0o600)

    with locked():
        saved = read_claim(read_key_states(require_readable=True))
        reservation = saved[1].get("postmaster") if saved is not None else None
        if (reservation is None or reservation["stage"] != "direct-relay-ready"
                or reservation["entry_id"] != claim.entry_id or not _owns_attempt(reservation)):
            raise ValueError("the relay no longer owns the key")

    unconfirmed = RelayAcceptanceUnconfirmed(stage="relay-unconfirmed", entry_id=claim.entry_id,
        owner_pid=reservation["owner_pid"], owner_start=reservation["owner_start"])
    if not isinstance(receipt, NoRelayTranscriptReceipt):
        saved_receipt = receipt.copy()
        saved_receipt["offsets"] = relay_transcript_offsets(receipt["session"])
        unconfirmed["transcript_receipt"] = saved_receipt
    try:
        refused = start_write()
        if refused is None:
            with locked():
                states = read_key_states(require_readable=True)
                saved = read_claim(states)
                if saved is None or saved[1].get("postmaster") != reservation:
                    raise ValueError("the relay no longer owns the key")
                state, marker = saved
                marker["postmaster"] = unconfirmed
                if "batch_submission" in state:
                    start_batch_submission(state, reservation["owner_pid"], reservation["owner_start"])
                write_key_states(states)
    except (OSError, ValueError):
        if finish_write is not None:
            clear_incomplete_frame()
        raise
    if refused is not None:
        if finish_write is not None:
            clear_incomplete_frame()
        return refused
    if finish_write is None:
        return None
    refused = finish_write()
    if refused is not None:
        clear_incomplete_frame()
    return refused


def record_postmaster_result(message: Message, entry_id: str,
                             delivery: postmaster.Delivered | postmaster.RelayRequired) -> None:
    """Persist resolution before the postmaster client removes its receipt."""
    if message.key is None:
        return
    with key_states() as states:
        marker = pending_deliveries(states.get(message.key, {"last": {}})).get(message.to)
        if marker is None or "postmaster" not in marker:
            return
        reservation = marker["postmaster"]
        if (reservation["entry_id"] != entry_id or not _owns_attempt(reservation)
                or reservation["stage"] not in ("reserved", "publishing")):
            return
        if isinstance(delivery, postmaster.Delivered):
            _ = resolve_postmaster_claim(states, message.key, message.to, reservation, "delivered")
        elif reservation["stage"] == "publishing" and delivery.reason in ("failed", "expired", "unclaimed"):
            _ = resolve_postmaster_claim(states, message.key, message.to, reservation,
                "withdrawn" if delivery.reason == "unclaimed" else delivery.reason)


def finish_postmaster_claim(message: Message, entry_id: str,
                            delivery: postmaster.Delivered | postmaster.RelayRequired, *, recipient: StableRecipient) -> bool:
    """Keep fallback ownership under the registered session until delivery ends."""
    if message.key is None:
        return True
    record_postmaster_result(message, entry_id, delivery)
    with key_states(require_readable=review_hold.PauseFiles.for_key(message.key) is not None) as states:
        state = states.get(message.key, {"last": {}})
        marker = pending_deliveries(state).get(message.to)
        if marker is None or "postmaster" not in marker:
            return False
        reservation = marker["postmaster"]
        if reservation["entry_id"] != entry_id or not _owns_attempt(reservation):
            return False
        if isinstance(delivery, postmaster.Delivered):
            state["last"][message.to] = marker["started"]
            save_key_handoff(state, message.to, marker["started"], None)
            previous = state["last"].get(recipient.value)
            if previous is None or datetime.fromisoformat(previous) <= datetime.fromisoformat(marker["started"]):
                state["last"][recipient.value] = marker["started"]
                save_key_handoff(state, recipient.value, marker["started"], None)
            if message.once_per_key:
                accept_once_locked(states, message.key)
            save_handoff_arrival(state, message.to, message)
            return True
        if reservation["stage"] == "publishing":
            return False
        owner = PostmasterOwner(entry_id=entry_id, owner_pid=reservation["owner_pid"],
                                owner_start=reservation["owner_start"])
        marker["postmaster"] = (DirectRelayReady(stage="direct-relay-ready", **owner) if message.once_per_key
                                else RelayRetryBlocked(stage="relaying", **owner))
        return True


def complete_postmaster_fallback(message: Message, recipient: StableRecipient, entry_id: str,
                                 at: datetime, result: Result, *,
                                 receipt: RelayTranscriptReceipt | None = None) -> bool | RelayTriesExhausted:
    """Record the relay result before releasing ownership."""
    if message.key is None:
        return True
    with key_states(require_readable=review_hold.PauseFiles.for_key(message.key) is not None) as states:
        state = states.get(message.key, {"last": {}})
        marker = pending_deliveries(state).get(message.to)
        if marker is None or "postmaster" not in marker:
            return False
        reservation = marker["postmaster"]
        stages = ("direct-relay-ready", "relay-unconfirmed", "relaying") if message.once_per_key else ("direct-relay", "relaying")
        if (reservation["stage"] not in stages or reservation["entry_id"] != entry_id
                or not _owns_attempt(reservation)):
            return False
        attempt = message.claude_attempt
        director = isinstance(attempt, ClaudeDeliveryAttempt) and attempt.director_group
        if director and isinstance(result, (UncertainRelayDelivery, RelayTransportFailure)):
            save_director_retry(state, message.key, message.to.removeprefix(SESSION_PREFIX), message.to, marker,
                                entry_id, submitted=isinstance(result, UncertainRelayDelivery))
        if isinstance(result, UncertainRelayDelivery) and not director:
            if reservation["stage"] != "relay-unconfirmed":
                reservation = RelayAcceptanceUnconfirmed(stage="relay-unconfirmed", entry_id=entry_id,
                    owner_pid=reservation["owner_pid"], owner_start=reservation["owner_start"])
                marker["postmaster"] = reservation
            if receipt is not None and "transcript_receipt" not in reservation:
                reservation["transcript_receipt"] = receipt
            if (not message.review_batch
                    and count_unconfirmed_relay(marker, review_delivery=message.review_delivery, first=True)):
                return RelayTriesExhausted(RELAY_FAILED)
            return True
        if result.outcome in ("failed", "refused"):
            release_postmaster_claim(state, message.to, marker)
            if message.review_batch:
                _ = state.pop("batch_submission", None)
            return True
        if result.outcome not in ("sent", "queued", "kept"):
            return False
        later = state["last"].get(recipient.value)
        newer = later is not None and datetime.fromisoformat(later) > at
        wait = result_wait(result)
        drained = drained_review(state, message.key, recipient.value, wait)
        for slot in (message.to,) if newer else (message.to, recipient.value):
            state["last"][slot] = marker["started"]
            if not drained:
                save_key_handoff(state, slot, marker["started"], wait, text_hash(message.text) if wait else "")
        if message.once_per_key:
            accept_once_locked(states, message.key)
        if result.outcome == "sent":
            save_handoff_arrival(state, message.to, message)
        if message.review_delivery and result.outcome == "sent":
            _ = state.get("delivery_copies", {}).pop(recipient.value, None)
            _ = state.get("review_receipts", {}).pop(recipient.value, None)
            _ = state.get("worker_sessions", {}).pop(recipient.value, None)
            if notice := state.get("review_notices", {}).pop(recipient.value, ""):
                _ = states.pop("kept-attempt:" + notice, None)
        _ = state.get("pending", {}).pop(message.to, None)
        return not newer


OWN_PROCESS_START: dict[int, process_start.Started] = {}


def owner_start(pid: int) -> process_start.ProcessStart:
    """Keep only a confirmed start for this process. A child has a different PID."""
    if pid != os.getpid():
        return process_start.process_start(pid)
    if pid in OWN_PROCESS_START:
        return OWN_PROCESS_START[pid]
    observed = process_start.process_start(pid)
    if isinstance(observed, process_start.Started):
        OWN_PROCESS_START[pid] = observed
    return observed


def _owner_released(record: Mapping[str, object]) -> bool:
    """Reclaim only a gone process or a confirmed replacement."""
    pid = record.get("owner_pid")
    if not isinstance(pid, int) or isinstance(pid, bool):
        return False
    observed = process_start.process_start(pid)
    if isinstance(observed, (process_start.Gone, process_start.Zombie)):
        return True
    saved = record.get("owner_start")
    return isinstance(observed, process_start.Started) and isinstance(saved, str) and bool(saved) and observed.start != saved



def _owns_attempt(record: Mapping[str, object]) -> bool:
    """Only the original live process can complete its owned attempt."""
    if "owner_pid" not in record:
        return True
    if record["owner_pid"] != os.getpid():
        return False
    observed = owner_start(os.getpid())
    return isinstance(observed, process_start.Started) and observed.start == record.get("owner_start")


def _finish_clearing(state: KeyState) -> None:
    """Project a clearing record while the caller holds the key lock."""
    if "clearing" in state:
        record = state["clearing"]
        _record_emergency_locked(emergency_identity(record), record)
        del state["clearing"]
    if "clearings" in state:
        for record in state["clearings"].values():
            _record_emergency_locked(emergency_identity(record), record)
        del state["clearings"]


def push_slot(state: KeyState, push: PushIdentity) -> str:
    """Find a saved send, including the matching legacy user slot."""
    slot = push.state_slot
    if slot in state["last"] or USER not in state["last"]:
        return slot
    saved = state.get("user_question")
    if saved is not None:
        return USER if PushIdentity(saved["source"], push.key, saved["reference"]) == push else slot
    return USER if push.question is None else slot


def migrate_push_slot(state: KeyState, push: PushIdentity) -> str:
    slot = push_slot(state, push)
    if slot != USER:
        return slot
    slot = push.state_slot
    state["last"][slot] = state["last"].pop(USER)
    _ = state.pop("user_question", None)
    pending = state.get("pending", {})
    if USER in pending:
        pending[slot] = pending.pop(USER)
    return slot


def claim(message: Message, recipient: StableRecipient, repeat: timedelta | None, at: datetime, *,
          delivery_limit: float,
          legacy_aliases: tuple[str, ...] = (), live: bool = False, postmaster_recipient: str = "",
          clears_when: str = "", posted_on: str = "", emergency: bool = False,
          codex_pane_attempt: PendingDelivery | None = None,
          push: PushIdentity | None = None) -> ClaimGranted | RepeatAccepted | RepeatPending:
    """Check acceptance before recording an attempt under the stable recipient.

    The lock prevents overlapping sends with one key from both sending.
    Check known transport aliases for earlier attempts.
    With `live`, the window is the lifetime of an emergency push.
    """
    if message.key is None:
        return ClaimGranted()
    addresses = (recipient.value, *legacy_aliases)
    with key_states(require_readable=codex_pane_attempt is not None) as states:
        state: KeyState = states.get(message.key, {"last": {}})
        if (codex_pane_attempt is not None and message.once_per_key
                and not isinstance(message.acceptance, StaffTransportAcceptance)
                and (state.get("once_accepted") or state.get("once_confirmed"))):
            return RepeatAccepted(ONCE_ACCEPTED)
        _finish_clearing(state)
        slot = recipient.value if push is None else migrate_push_slot(state, push)
        addresses = (slot, *legacy_aliases) if push is None else (slot,)
        for alias in (postmaster_recipient, recipient.value, *legacy_aliases):
            recorded = postmaster_claim(states, message.key, alias, review_delivery=message.review_delivery)
            if not isinstance(recorded, ClaimGranted):
                return recorded
        if "acknowledged" in state:
            return RepeatAccepted(acknowledged_skip_reason(message.key, state["acknowledged"]))
        pending = pending_deliveries(state)
        if codex_pane_unconfirmed(pending, addresses, at, repeat):
            return RepeatCodexPanePending(CODEX_PANE_UNCONFIRMED)
        for alias in addresses:
            attempt = pending.get(alias)
            if attempt is None or "owner_pid" not in attempt or attempt["started"] != state["last"].get(alias):
                continue
            if not _owner_released(attempt):
                if emergency or at - datetime.fromisoformat(attempt["started"]) < timedelta(seconds=attempt["limit_seconds"]):
                    return RepeatPending(f"key {message.key!r}: an earlier send to {recipient.value} is pending; not yet accepted")
                continue
            del state["last"][alias]
            if "pending" in state:
                _ = state["pending"].pop(alias, None)
        if copy := waiting_copy(message, state, addresses):
            return copy
        # An abandoned delivery must not block a window with no end.
        timestamps: list[str] = []
        for alias in addresses:
            timestamp = state["last"].get(alias)
            if timestamp is None:
                continue
            if expired_review_guard_hold(message, state, alias, timestamp, at):
                continue
            earlier = pending.get(alias)
            if earlier is not None and earlier["started"] == timestamp and (
                    earlier.get("codex_pane_unconfirmed")
                    or at - datetime.fromisoformat(timestamp) >= timedelta(seconds=earlier["limit_seconds"])):
                continue
            timestamps.append(timestamp)
        last = max(timestamps, key=datetime.fromisoformat) if timestamps else None
        unaccepted = any(alias in pending and pending[alias]["started"] == last
                         and not pending[alias].get("codex_pane_unconfirmed") for alias in addresses)
        pending_reason = f"key {message.key!r}: an earlier send to {recipient.value} is pending; not yet accepted"
        if last is not None and message.key.startswith("github.keys_cold:"):
            if unaccepted:
                return RepeatPending(pending_reason)
            return RepeatAccepted(f"key {message.key!r}: GitHub keys still cold; this event already sent its push")
        if repeat is not None and last is not None and at - datetime.fromisoformat(last) < repeat:
            if unaccepted:
                return RepeatPending(pending_reason)
            if repeat_window_applies(message):
                if live:
                    return RepeatAccepted(still_live(message.key, message.sender, datetime.fromisoformat(last), repeat, push=push))
                minutes = repeat.total_seconds() / 60
                wait = next((wait for alias in addresses if state["last"].get(alias) == last
                             and (wait := accepted_wait(state, alias, last)) is not None), None)
                return RepeatAccepted(key_window_skip_reason(message.key, recipient.value, last, minutes), wait)
        if prior := staff_session_delivery(message, state, pending, repeat, at):
            return prior
        attempt = (codex_pane_attempt if codex_pane_attempt is not None
                   else PendingDelivery(started=at.isoformat(), limit_seconds=delivery_limit, text_hash=text_hash(message.text)))
        if isinstance(message.claude_attempt, ClaudeDeliveryAttempt):
            attempt["recipient"] = _attempt_record(message.claude_attempt)
        accepted_before = state["last"].get(slot)
        previous = pending.get(slot)
        if (recipient.value == postmaster_recipient and accepted_before is not None
                and (previous is None or previous["started"] != accepted_before)):
            attempt["accepted_before"] = accepted_before
        if emergency or (not message.once_per_key and codex_pane_attempt is None):
            owner = owner_start(os.getpid())
            if isinstance(owner, process_start.Started):
                attempt.update(owner_pid=os.getpid(), owner_start=owner.start)
            elif emergency:
                return RepeatPending("emergency owner lifetime is unknown; not yet accepted")
        if clears_when:
            clearing = Emergency(key=message.key, sender=message.sender, check=clears_when, machine=posted_on,
                                 sent=at.isoformat(), expires=(at + emergency_lifetime()).isoformat())
            if push is not None and push.question is not None:
                clearing["question"] = push.question.reference
            if message.key.startswith("github.keys_cold:"):
                # A warm-check command also clears an interrupted cold-key claim.
                _record_emergency_locked(emergency_identity(clearing), clearing)
            elif emergency:
                attempt["clearing"] = clearing
            else:
                _record_emergency_locked(emergency_identity(clearing), clearing)
        state["last"][slot] = at.isoformat()
        state.setdefault("pending", {})[slot] = attempt
        states[message.key] = state
    return ClaimGranted()


def accept_sent(key: str, to: str, at: datetime, *, delivered: bool = True, push: PushIdentity | None = None,
                wait: HandoffWait | None = None) -> None:
    """Confirm only the claim owned by this accepted attempt."""
    with key_states() as states:
        state = states.get(key)
        if state is None:
            return
        slot = to if push is None else push_slot(state, push)
        pending = state.get("pending", {})
        owned = pending_deliveries(state).get(slot)
        if owned is None or owned["started"] != at.isoformat():
            return
        if not _owns_attempt(owned):
            return
        if delivered and "clearing" in owned:
            state.setdefault("clearings", {})[slot] = owned["clearing"]
        if not drained_review(state, key, slot, wait) and not drained_copy(state, key, owned["started"], wait):
            save_key_handoff(state, slot, owned["started"], wait, owned.get("text_hash", ""))
        del pending[slot]
        if not pending:
            del state["pending"]
    with key_states() as states:
        state = states.get(key)
        if state is not None:
            _finish_clearing(state)


def _settle_codex_pane_claim(key: str, recipient: StableRecipient, attempt: PendingDelivery, message: Message, *,
                             confirmed: bool) -> bool:
    """Save the confirmation or restore the claim if it is missing."""
    with key_states(require_readable=True) as states:
        state = states.setdefault(key, {"last": {}})
        address = recipient.value
        pending = state.get("pending", {})
        started = attempt["started"]
        if pending.get(address) != attempt or state["last"].get(address) != started:
            if address in state["last"] or address in pending:
                return False
            state["last"][address] = started
            pending[address] = attempt
            state["pending"] = pending
        if confirmed:
            del pending[address]
            if not pending:
                del state["pending"]
            if "codex_pane_logical_recipient" in attempt:
                logical_recipient = attempt["codex_pane_logical_recipient"]
                last = state["last"].get(logical_recipient)
                if last is None or datetime.fromisoformat(last) < datetime.fromisoformat(started):
                    state["last"][logical_recipient] = started
            if attempt.get("once_per_key"):
                accept_once_locked(states, key)
            save_handoff_arrival(state, attempt.get("codex_pane_logical_recipient", address), message)
    return confirmed


def user_emergency_key(sender: str, title: str) -> str:
    """The key an emergency push to the user goes with when the sender gives none: one per sender and
    title, so a repeat of one event is skipped and `send.py retire` can stop the push."""
    return f"user-emergency:{sender}:{hashlib.sha256(title.encode()).hexdigest()[:12]}"


def emergency_lifetime() -> timedelta:
    """How long Pushover repeats an emergency push that the user does not acknowledge."""
    # Imported here: only an emergency send reads it, and pushover's imports cost about 20 ms.
    from scripts.notify.pushover import EXPIRE_S
    return timedelta(seconds=EXPIRE_S)


def still_live(key: str, sender: str, sent: datetime, lifetime: timedelta, *, push: PushIdentity | None = None) -> str:
    """Why an emergency push to the user with this key is skipped: the first one still repeats."""
    zone = user_zone()
    arguments = ["send.py", "retire", "--to", USER, "--from", sender, "--key", key]
    if push is not None and push.question is not None:
        arguments += ["--reference", json.dumps(push.question.reference)]
    retire_command = shlex.join(arguments)
    return (f"an emergency push with key {key} went to the user at {sent.astimezone(zone):%H:%M:%S %Z} and is still"
            + f" live until {(sent + lifetime).astimezone(zone):%H:%M:%S %Z}; to send a new one, retire it first:"
            + f" {retire_command}")


def forget_sent(identity: PushIdentity, at: datetime | None = None) -> None:
    """Forget only this push's saved send."""
    _forget_delivery(identity.key, USER, at, push=identity)


def _forget_delivery(key: str, to: str, at: datetime | None, *, push: PushIdentity | None = None,
                     release_once: bool = False) -> None:
    """Remove this recipient's claim after a failed send.

    With `at`, keep the claim when a later attempt owns it.
    """
    with key_states() as states:
        state = states.get(key)
        if state is None:
            return
        slot = to if push is None else push_slot(state, push)
        if slot not in state["last"] or (at is not None and state["last"][slot] != at.isoformat()):
            return
        owned = pending_deliveries(state).get(slot)
        if at is not None and owned is not None and not _owns_attempt(owned):
            return
        if at is not None and owned is not None and "accepted_before" in owned:
            state["last"][slot] = owned["accepted_before"]
        else:
            del state["last"][slot]
            if release_once and not state["last"] and not state.get("once_confirmed"):
                _ = state.pop("once_accepted", None)
            save_key_handoff(state, slot, "", None)
            if slot == USER:
                _ = state.pop("user_question", None)
        if "pending" in state and (at is None or (owned is not None and owned["started"] == at.isoformat())):
            _ = state["pending"].pop(slot, None)
            if not state["pending"]:
                del state["pending"]
        if not state["last"] and not any(field in state for field in (
                "acknowledged", "once_accepted", "once_confirmed", "once_remote", "once_delivery_interrupted",
                "codex_batch_queue", "codex_batch_pane", "delay_notice_attempted",
                "legacy_worker_pane", "batch_submission", "producer_receipts", "clearing", "clearings",
                "review_notices", "missed_reviews", "review_receipts", "worker_sessions")):
            del states[key]


def acknowledge(key: str) -> str:
    with key_states() as states:
        state = states.setdefault(key, {"last": {}})
        if "acknowledged" in state:
            return f"{key}: already acknowledged at {state['acknowledged']}"
        state["acknowledged"] = now().isoformat()
    return f"{key}: acknowledged; sends with it are skipped until `send.py reopen {shlex.quote(key)}`"


def reopen(key: str) -> str:
    with key_states() as states:
        if states.pop(key, None) is None:
            return f"{key}: no record; nothing to reopen"
    return f"{key}: reopened; its next send goes out"


@dataclass(frozen=True)
class NoRelaySocketPid:
    """The address does not name a relay socket."""


def _relay_socket_pid(address: str) -> int | NoRelaySocketPid:
    path = Path(address.removeprefix("uds:"))
    if (path.is_absolute() and path.parent.name == "cc-socks" and path.suffix == ".sock"
            and len(path.stem) <= 10 and path.stem.isdecimal()):
        pid = int(path.stem)
        if 0 < pid <= 2_147_483_647:
            return pid
    return NoRelaySocketPid()


def relay_sender(address: str) -> str:
    """The name published by the process that owned this relay socket, if known."""
    pid = _relay_socket_pid(address)
    if isinstance(pid, NoRelaySocketPid):
        return ""
    identity = read_relay_sender(pid, STATE / "relay_senders")
    return identity.sender if isinstance(identity, SavedRelaySender) else ""


def socket_sender(address: str, metadata: dict[str, object]) -> str:
    """Prefer the relay's saved identity, then the legacy queue's recipient metadata."""
    return (relay_sender(address)
            or next((as_str(metadata.get(field)) for field in ("to_name", "to-name", "recipient_name")
                     if as_str(metadata.get(field))), "")
            or (as_str(metadata.get("to")) if not as_str(metadata.get("to")).startswith("uds:") else ""))


def dead_socket_reason(address: str, name: str = "") -> str:
    name = name or socket_sender(address, {})
    return (f"dead socket {address}; relay sender {name or '(unknown)'} has no live session; message not queued")


def socket_recipient(address: str, records: list[sessions.SessionRecord],
                     membership: staff.StaffSnapshot) -> ClaudeRecipient | RecipientLookupFailed:
    """Keep the requested socket when its registry owner is unique."""
    owners = {record["sessionId"] for record in records if record["messagingSocketPath"] == address[4:]}
    if len(owners) > 1:
        return RecipientLookupFailed("the messaging socket has conflicting Claude registry owners")
    if owners:
        owner = _conversation_staff_owner(owners.pop(), membership)
        checked = _checked_staff_recipient(address, owner)
        if isinstance(checked, RecipientLookupFailed):
            usage_error(checked.reason)
    elif isinstance(_relay_socket_pid(address), NoRelaySocketPid):
        return RecipientLookupFailed(dead_socket_reason(address))
    return ClaudeRecipient(address)


class NativeRelayReply(NamedTuple):
    address: str


def _named_reply(sender: str, membership: staff.StaffSnapshot) -> ConversationRecipient | NoRelayReplyMailbox:
    if sender and sender != "send.py":
        owner = membership.by_id(staff.StaffId(sender)) or _conversation_staff_owner(sender, membership)
        member = _checked_staff_recipient(sender, owner)
        if isinstance(member, NoStaffRecipient):
            member = resolve_staff_recipient(sender, membership)
        if isinstance(member, staff.StaffRow) and member.current_session:
            return ConversationRecipient(machine(), str(member.current_session))
    return NO_RELAY_REPLY_MAILBOX


def _native_reply(pid: int, sender: str, membership: staff.StaffSnapshot, *, before_ns: int | None = None,
                  expected_start: str = "") -> NativeRelayReply | ClaudeRoutingFailed:
    named = _named_reply(sender, membership)
    if isinstance(named, ConversationRecipient):
        remove_dead_identity(pid, STATE / "relay_senders")
        return NativeRelayReply(named.address)
    address = relay_reply_address(pid, STATE / "relay_senders", before_ns=before_ns, expected_start=expected_start)
    with suppress(ValueError):
        if not isinstance(read_sender_stamp(address), UnavailableSender):
            return NativeRelayReply(address)
    return ClaudeRoutingFailed(unit_lookup.ClaudeSocketAbsent("the relay sender has no verified address"))


def _live_reply_attempt(message: Message, pid: int, membership: staff.StaffSnapshot,
                        expected_start: str = "") -> RelayAttempt | None:
    path = message.to.removeprefix("uds:")
    if not Path(path).exists():
        return None
    started = sessions.process_start(pid)
    if not started or expected_start and started != expected_start:
        return None
    identity = live_relay_identity(pid, STATE / "relay_senders")
    if not isinstance(identity, RelayIdentity):
        return None
    recipient = RelayProcessRecipient(machine(), pid, started, _named_reply(identity.sender, membership))
    attempt = ClaudeDeliveryAttempt(recipient, pid, started, path)
    return RelayAttempt(replace(message, claude_attempt=attempt))


def _socket_delivery_plan(message: Message, registry: sessions.RegistryRead,
                          records: list[sessions.SessionRecord], membership: staff.StaffSnapshot,
                          mailbox: ClaudeMailbox | NoRelayReplyMailbox) -> RelayPlan | NativeRelayReply:
    path = message.to.removeprefix("uds:")
    pid = _relay_socket_pid(message.to)
    if registry.unreadable and (isinstance(pid, int) or isinstance(mailbox, ConversationRecipient)):
        return ClaudeRoutingFailed(unit_lookup.ClaudeSocketAbsent("the Claude registry is unreadable"))
    owners = {record["sessionId"] for record in records if record["messagingSocketPath"] == path}
    if len(owners) > 1:
        return ClaudeRoutingFailed(unit_lookup.ClaudeOwnerMismatch("the messaging socket has conflicting Claude registry owners"))
    if owners:
        target = ConversationRecipient(machine(), owners.pop())
        if isinstance(mailbox, NoRelayReplyMailbox):
            mailbox = target
        elif conversation_recipient(mailbox) != target:
            return ClaudeRoutingFailed(unit_lookup.ClaudeOwnerMismatch("the requested socket names a different Claude conversation"))
        plan = _claude_delivery_plan(message, mailbox, registry, records)
        if isinstance(plan, RelayAttempt) and plan.message.to != message.to:
            return ClaudeRoutingFailed(unit_lookup.ClaudeOwnerMismatch("the requested socket differs from the proved Claude owner's socket"))
        return plan
    if registry.unreadable:
        return ClaudeRoutingFailed(unit_lookup.SocketUnavailable("the Claude registry is unreadable"))
    if isinstance(pid, NoRelaySocketPid):
        return ClaudeRoutingFailed(unit_lookup.SocketUnavailable(dead_socket_reason(message.to)))
    live = _live_reply_attempt(message, pid, membership)
    if live is not None:
        return live
    sender = relay_sender(message.to)
    named = _named_reply(sender, membership)
    if isinstance(named, ConversationRecipient):
        remove_dead_identity(pid, STATE / "relay_senders")
        plan = _claude_delivery_plan(message, named, registry, records)
        if isinstance(plan, RelayAttempt):
            return plan
    return _native_reply(pid, "", membership)


def _current_staff_session(
    selection: FixedStaffLookup,
    target: ExpectedStaffSession | postmaster.RegisteredClaudeRecipient,
) -> VerifiedStaffDestination | RecipientLookupFailed:
    """Check the current staff row after any Claude registry read."""
    try:
        records = [] if isinstance(target, ExpectedStaffSession) else sessions.live_sessions()
        member = selection.member(staff.snapshot())
    except (OSError, ValueError, staff.StaffRefused) as error:
        return RecipientLookupFailed(f"could not check the current session for staff ID {selection.to}: {error}")
    if isinstance(member, RecipientLookupFailed):
        return member
    if isinstance(target, ExpectedStaffSession):
        if member.current_session != target.session_id:
            return RecipientLookupFailed(f"the session changed for staff ID {selection.to}")
        return VerifiedStaffDestination(target.session_id)
    session = sessions.addressed(f"session:{member.current_session}", records)
    if session is None:
        return RecipientLookupFailed(f"no live Claude session answers to staff ID {selection.to}")
    address = f"uds:{session['messagingSocketPath']}"
    if sessions.addressed(address, records) != session:
        return RecipientLookupFailed(f"the socket no longer belongs to staff ID {selection.to}")
    if (
        session["sessionId"] != target.session["sessionId"]
        or session["messagingSocketPath"] != target.session["messagingSocketPath"]
        or session["pid"] != target.session["pid"]
        or session.get("procStart") != target.session.get("procStart")
    ):
        return RecipientLookupFailed(f"the session or socket changed for staff ID {selection.to}")
    return VerifiedStaffDestination(address)


def _fixed_staff_relay_plan(message: Message, selection: FixedStaffLookup) -> RelayAttempt | ClaudeRoutingFailed:
    """Bind the current staff session to its checked Claude socket."""
    try:
        registry = sessions.read_registry()
        records = sessions.running_records(registry)
        membership = staff.snapshot()
        member = selection.member(membership)
    except (OSError, ValueError, staff.StaffRefused) as error:
        return ClaudeRoutingFailed(unit_lookup.SocketUnavailable(
            f"could not check the current session for staff ID {selection.to}: {error}"))
    if isinstance(member, RecipientLookupFailed):
        return ClaudeRoutingFailed(unit_lookup.SocketUnavailable(member.reason))
    mailbox = StaffClaudeRecipient(member.id, ConversationRecipient(machine(), str(member.current_session)))
    plan = _claude_delivery_plan(message, mailbox, registry, records)
    if isinstance(plan, SessionIdWithoutLiveRecipient):
        return ClaudeRoutingFailed(unit_lookup.SocketUnavailable(
            f"no live Claude session answers to staff ID {selection.to}"))
    if isinstance(plan, ClaudeRoutingFailed):
        return plan
    attempt = plan.message.claude_attempt
    assert isinstance(attempt, ClaudeDeliveryAttempt)
    return RelayAttempt(replace(plan.message, claude_attempt=replace(attempt, staff_requirement=selection)))


def _can_keep_transport(options: Options, message: Message, pause: PauseDelivery) -> bool:
    """Only a new send needs a queue row. A release already owns its copy."""
    acceptance = message.acceptance
    if isinstance(acceptance, StaffTransportAcceptance):
        acceptance = acceptance.previous
    return (options.kept_entry is None and pause is PauseDelivery.ORDINARY and not options.director_release
            and not message.review_batch and not isinstance(acceptance, MovePromptAcceptance))


def relay_socket(message: Message, timeout: float, *,
                 selection: RecipientSelection | NoFixedStaffLookup = NO_FIXED_STAFF_LOOKUP,
                 review_session: str = "", pinned_generation: bool = False) -> tuple[Message, Result]:
    """Retry only a confirmed socket miss and preserve the selected mailbox."""
    def fixed_plan(target: FixedStaffLookup) -> RelayAttempt | ClaudeRoutingFailed:
        plan = _fixed_staff_relay_plan(message, target)
        if review_session and isinstance(plan, RelayAttempt):
            owner = plan.message.claude_attempt
            assert isinstance(owner, ClaudeDeliveryAttempt) and isinstance(owner.recipient, StaffClaudeRecipient)
            if owner.recipient.current.conversation != review_session:
                return ClaudeRoutingFailed(unit_lookup.ClaudeOwnerMismatch("the review recipient changed before delivery"))
        return plan

    if isinstance(selection, FixedStaffLookup):
        plan = fixed_plan(selection)
        if isinstance(plan, ClaudeRoutingFailed):
            return message, RecipientNotReached("failed", plan.failure.reason)
        message = plan.message
    attempt = message.claude_attempt
    if not isinstance(attempt, ClaudeDeliveryAttempt):
        return message, RecipientNotReached("failed", "no Claude delivery attempt was selected")
    started = time.monotonic()
    result = relay(message, timeout)
    if not isinstance(result, ConfirmedSocketMiss) or pinned_generation:
        return message, result
    if isinstance(selection, FixedStaffLookup):
        replacement = fixed_plan(selection)
        if isinstance(replacement, ClaudeRoutingFailed):
            return message, RecipientNotReached("failed", f"{result.detail}; {replacement.failure.reason}")
        if replacement.message.to == message.to:
            return message, RecipientNotReached("failed", f"{result.detail}; no replacement socket for staff ID {selection.to}")
        retried = relay(replacement.message, max(1.0, timeout - (time.monotonic() - started)))
        return replacement.message, retried
    mailbox = attempt.recipient
    if isinstance(mailbox, RelayProcessRecipient):
        mailbox = mailbox.reply_to
    if isinstance(mailbox, NoRelayReplyMailbox):
        return message, result
    try:
        registry = sessions.read_registry()
        # A staff mailbox follows the member's current session.
        if isinstance(mailbox, StaffClaudeRecipient):
            member = staff.snapshot().by_id(mailbox.staff_id)
            if member is None or member.awaits_legacy_removal:
                return message, RecipientNotReached("failed", "the staff recipient is unavailable")
            mailbox = StaffClaudeRecipient(member.id, ConversationRecipient(machine(), str(member.current_session)))
        plan = _ordinary_claude_delivery_plan(message, mailbox, registry, sessions.running_records(registry))
    except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        if message.socket_reply:
            return message, ReplacementPlanFailed("failed", f"{result.detail}; {error}")
        if isinstance(message.acceptance, OrdinarySendAcceptance):
            raise
        return message, RecipientNotReached("failed", f"{result.detail}; {error}")
    if isinstance(plan, ClaudeRoutingFailed):
        return message, ReplacementPlanFailed("failed", plan.failure.reason)
    address = conversation_recipient(mailbox).address
    if isinstance(plan, SessionIdWithoutLiveRecipient) or plan.message.claude_attempt == attempt:
        return message, ConfirmedSocketMiss("queued", result.detail, receiver=address)
    retried = relay(plan.message, max(1.0, timeout - (time.monotonic() - started)))
    if retried.outcome in ("sent", "queued"):
        retried = retried._replace(receiver=address)
    return plan.message, retried


class SocketReplyOutcome(Enum):
    UNCONFIRMED = "attempt without a receipt"
    SENT = "sent"
    FAILED = "failed"


def socket_reply_outcomes(attempts: dict[str, int] | None = None) -> dict[str, SocketReplyOutcome]:
    """Each attempt needs a result; counts also distinguish retries with equal timestamps."""
    outcomes: dict[str, SocketReplyOutcome] = {}
    if attempts is None:
        attempts = {}
    results: dict[str, int] = {}
    for filename, counts in (("socket-recovery-attempts.jsonl", attempts), ("log.jsonl", results)):
        try:
            with (STATE / filename).open(encoding="utf-8") as handle:
                for line in handle:
                    entry = as_dict(loads(line))
                    if "kept_event" in entry:
                        continue
                    key = as_str(entry.get("key"))
                    if key.startswith("socket-recovery:"):
                        counts[key] = counts.get(key, 0) + 1
                        if filename == "log.jsonl":
                            outcomes[key] = (SocketReplyOutcome.SENT if entry.get("outcome") == "sent"
                                             else SocketReplyOutcome.FAILED)
        except FileNotFoundError:
            pass
    for key, count in attempts.items():
        if count > results.get(key, 0):
            outcomes[key] = SocketReplyOutcome.UNCONFIRMED
    return outcomes


def socket_archive_path(name: str, content: bytes = b"") -> Path:
    """Never replace an archive; an identical entry is a completed earlier checkpoint."""
    archive = STATE / "socket-queue-archive"
    archive.mkdir(parents=True, exist_ok=True)
    target = archive / name
    while target.exists():
        if content and target.read_bytes() == content:
            return target
        target = archive / ("_" + target.name)
    return target


def drain_socket_queues() -> tuple[int, list[str]]:
    """Only the explicit drain holds this lock; normal messages do not wait for its relays."""
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / ".drain-sockets.lock").open("w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return recover_socket_queues(sessions.read_registry(), now())


@dataclass
class SocketQueueCheckpoint:
    path: Path
    content: bytes

    def check_current(self) -> None:
        if self.path.read_bytes() != self.content:
            raise OSError(f"socket queue changed during the drain: {self.path}")

    def rewrite(self, remaining: list[QueueRow], *, delivered: QueuedMessage | None = None) -> None:
        with locked():
            self.check_current()
            if delivered is not None:
                settle_queue_waits_locked((delivered,), None)
            _rewrite_queue(self.path, remaining)
            self.content = b"".join(row.raw for row in remaining)

    def save_identity(self, remaining: list[QueueRow], row: ReadableQueueRow, identity: str) -> ReadableQueueRow:
        if row.message.get("socket_recovery") == identity:
            return row
        entry = row.message.copy()
        entry["socket_recovery"] = identity
        saved = _new_queue_row(entry)
        remaining[remaining.index(row)] = saved
        self.rewrite(remaining)
        return saved


def finish_socket_reply(checkpoint: SocketQueueCheckpoint, remaining: list[QueueRow],
                        row: ReadableQueueRow, line: str, *, delivered: bool = False) -> None:
    """Report and flush before the checkpoint removes the evidence a rerun needs."""
    print(line, flush=True)
    remaining.remove(row)
    checkpoint.rewrite(remaining, delivered=row.message if delivered else None)


def _saved_mailbox_key(entry: QueuedMessage) -> str:
    """Return the queue key only when the persisted recipient fields agree."""
    address = entry["to"]
    stable = entry.get("stable_recipient", "")
    if entry.get("peer_host") and stable.startswith("peer:"):
        return stable
    if "claude_recipient" in entry:
        saved = entry["claude_recipient"]
        if saved["machine"] != machine():
            return ""
        if saved["kind"] == "conversation":
            owner = f"session:{saved['conversation']}"
            if "staff_id" in saved or address != owner and not address.startswith("uds:"):
                return ""
        else:
            staff_id = saved.get("staff_id", "")
            owner = f"staff:{staff_id}"
            if address not in (owner, staff_id):
                return ""
        if stable and stable != owner:
            return ""
        if address.startswith("uds:") and "generation" in saved and address[4:] != saved["generation"]["socket"]:
            return ""
        return owner
    if address.startswith("session:"):
        return address if not stable or stable == address else ""
    if address.startswith("uds:"):
        return stable if stable.startswith("session:") and stable[8:] else ""
    if address.startswith("staff:"):
        return address if not stable or stable == address else ""
    if stable.startswith("staff:"):
        return stable if address == stable[6:] else ""
    return stable


def _saved_claude_mailbox(entry: QueuedMessage, membership: staff.StaffSnapshot) -> ClaudeMailbox | NoRelayReplyMailbox:
    key = _saved_mailbox_key(entry)
    if key.startswith("session:") and key[8:]:
        return ConversationRecipient(machine(), key[8:])
    if key.startswith("staff:"):
        member = membership.by_id(staff.StaffId(key[6:]))
        if member is not None:
            return StaffClaudeRecipient(member.id, ConversationRecipient(machine(), str(member.current_session)))
    return NO_RELAY_REPLY_MAILBOX


def _socket_recovery_id(path: Path, index: int, row: ReadableQueueRow) -> str:
    saved = row.message.get("socket_recovery", "")
    if saved:
        return saved
    raw = row.raw.removesuffix(b"\n").removesuffix(b"\r")
    return "socket-recovery:" + hashlib.sha256(f"{path.name}:{index}:".encode() + raw).hexdigest()


RELAY_REPLY_PREFIX = "relay-reply:"


def _keep_relay_reply(message: Message, at: datetime, mailbox: ClaudeMailbox | NoRelayReplyMailbox = NO_RELAY_REPLY_MAILBOX,
                      *, submitted: bool = False) -> QueuedHandoff:
    reason = "Waiting for a verified reply address"
    message.acceptance.start()
    entry = _queue_entry(message, reason, at)
    if message.key and message.review_queue_recipient:
        entry["review_recipient"] = message.review_queue_recipient
    if submitted:
        entry["prior_copies"] = 1
    if message.urgent:
        entry["urgent"] = True
    if message.once_per_key and entry["key"] is not None:
        entry["once_per_key"] = True
    pid = _relay_socket_pid(message.to)
    if isinstance(mailbox, ConversationRecipient):
        entry["stable_recipient"] = mailbox.address
    elif isinstance(pid, int):
        entry["relay_sender"] = relay_sender(message.to)
        if started := sessions.process_start(pid):
            entry["relay_started"] = started
    path = STATE / "unresolved-replies" / f"{uuid.uuid4().hex}.jsonl"
    identity = staff.StaffId(RELAY_REPLY_PREFIX + path.stem)
    try:
        armed = review_hold.arm_kept_timer(identity, at.timestamp() + 60)
    except BaseException:
        _write_queue(path, [_new_queue_row(entry)])
        _end_relay_reply(path, entry)
        raise
    if not armed:
        path = path.with_name("unarmed-" + path.name)
        identity = staff.StaffId(RELAY_REPLY_PREFIX + path.stem)
    _write_queue(path, [_new_queue_row(entry)])
    if not armed:
        try:
            _ = review_hold.start_kept_delivery(identity)
        except BaseException:
            _end_relay_reply(path, entry)
            raise
    _save_transport_proof(message.acceptance, "rejected")
    return QueuedHandoff("kept", reason)


def _reply_notice(entry: QueuedMessage, reason: str) -> None:
    if entry["key"] is not None:
        _forget_delivery(entry["key"], entry.get("review_recipient", entry["to"]),
                         datetime.fromisoformat(entry["time"]), release_once=queued_once(entry))
    entry["summary"] = "Send this reply again to the current address.\n" + entry["text"]
    queue_delivery_notice(entry, staff.snapshot(), reason)


def _end_relay_reply(path: Path, entry: QueuedMessage, reason: str = "has no verified reply address") -> None:
    entry["kept_id"] = path.stem
    _reply_notice(entry, reason)
    archive = STATE / "undelivered-replies" / path.name
    archive.parent.mkdir(parents=True, exist_ok=True)
    with suppress(FileNotFoundError):
        _ = path.replace(archive)


def _recover_relay_replies(at: datetime, registry: sessions.RegistryRead) -> None:
    for path in (STATE / "unresolved-replies").glob("*.jsonl"):
        try:
            _recover_relay_reply(path, at, registry)
        except (OSError, ValueError) as error:
            print(f"relay reply recovery: {path}: {error}", file=sys.stderr)


def _recover_relay_reply(path: Path, at: datetime, registry: sessions.RegistryRead) -> None:
    with kept_turn(RELAY_REPLY_PREFIX + path.stem) as acquired:
        if acquired:
            _recover_claimed_reply(path, at, registry)


def _recover_claimed_reply(path: Path, at: datetime, registry: sessions.RegistryRead) -> None:
    rows = _read_queue_rows(path)
    if len(rows) != 1 or not isinstance(rows[0], ReadableQueueRow):
        return
    entry = rows[0].message
    copies = entry.get("prior_copies", 0)
    limit = delivery_copy_limit()
    if copies >= limit:
        _end_relay_reply(path, entry, "reached the reply delivery limit")
        return
    if at >= datetime.fromisoformat(entry["time"]) + timedelta(minutes=15):
        _end_relay_reply(path, entry)
        return
    if registry.unreadable:
        return
    owners = {SESSION_PREFIX + row["sessionId"] for row in sessions.running_records(registry)
              if row["messagingSocketPath"] == entry["to"][4:]}
    if "stable_recipient" in entry:
        address = _saved_mailbox_key(entry)
        if not address.startswith(SESSION_PREFIX) or owners - {address}:
            return
    else:
        pid = _relay_socket_pid(entry["to"])
        if isinstance(pid, NoRelaySocketPid) or owners:
            return
        sender = entry["relay_sender"] if "relay_sender" in entry else relay_sender(entry["to"])
        membership = staff.snapshot()
        message = Message(entry["to"], entry["from"], entry["summary"], entry["text"], entry["key"],
                          entry.get("shown_sender", entry["from"]), stamp=read_sender_stamp(entry.get("sender_native_id", "unavailable")),
                          sent_header=queued_sent_line(entry["time"]), urgent=entry.get("urgent", False))
        live = _live_reply_attempt(message, pid, membership, entry.get("relay_started", ""))
        if live is not None:
            entry["prior_copies"] = copies + 1
            _write_queue(path, [_new_queue_row(entry)])
            result = relay(live.message, delivery_timeout())
            # Reserve before submission. Restore the budget only when the relay proves it sent no bytes.
            if isinstance(result, RecipientNotReached) or result.outcome == "refused":
                entry["prior_copies"] = copies
                _write_queue(path, [_new_queue_row(entry)])
            if result.outcome == "sent":
                log(message, result, at)
                path.unlink(missing_ok=True)
                return
            log(message, QueuedHandoff("kept", result.detail), at)
            if entry["prior_copies"] >= limit:
                _end_relay_reply(path, entry, "reached the reply delivery limit")
                return
            if not isinstance(result, ConfirmedSocketMiss):
                return
        target = _native_reply(pid, sender, membership, before_ns=path.stat().st_mtime_ns,
                               expected_start=entry.get("relay_started", ""))
        if not isinstance(target, NativeRelayReply):
            return
        address = target.address
    if entry["key"] and "review_recipient" not in entry:
        entry["review_recipient"] = entry["to"]
    entry["to"] = entry["stable_recipient"] = address
    entry["socket_reply"] = True
    entry["kept_after_busy"] = True
    entry["kept_id"] = path.stem
    entry["kept_notice_at"] = at.timestamp() + conf.read("send").number("session_batch_minutes") * 60
    destination = queue_for(address)
    with locked():
        if not path.exists():
            return
        existing = _read_queue_rows(destination)
        if not any(isinstance(row, ReadableQueueRow) and row.message.get("kept_id") == path.stem for row in existing):
            existing.insert(0, _new_queue_row(entry))
            _write_queue(destination, existing)
        path.unlink()
    _ = review_hold.request_kept_delivery(staff.StaffId(address))


def _archive_socket_reply(checkpoint: SocketQueueCheckpoint, remaining: list[QueueRow],
                          row: ReadableQueueRow, identity: str) -> None:
    target = socket_archive_path(f"{file_name(identity)}.jsonl", row.raw)
    if not target.exists():
        write_bytes_atomic(target, row.raw)
    entry = row.message.copy()
    entry["kept_id"] = identity
    _reply_notice(entry, "reached the reply delivery limit")
    finish_socket_reply(checkpoint, remaining, row, f"KEPT: reply reached the copy limit. Archive {target}")


def recover_socket_queues(registry: sessions.RegistryRead, at: datetime) -> tuple[int, list[str]]:
    """With the drain lock held, retry bound replies and archive uncertain deliveries."""
    records = sessions.running_records(registry)
    membership = staff.snapshot()
    _recover_relay_replies(at, registry)
    attempts: dict[str, int] = {}
    outcomes = socket_reply_outcomes(attempts)
    limit = delivery_copy_limit()
    old_files: list[tuple[SocketQueueCheckpoint, list[datetime]]] = []
    lines: list[str] = []
    code = 0
    for path in sorted((STATE / "queue").glob("uds__*.sock.jsonl")):
        try:
            remaining = _read_queue_rows(path)
        except (OSError, UnicodeError) as error:
            lines.append(f"unresolved socket queue {path}: unreadable ({error}); left in place")
            code = EXIT["failed"]
            continue
        checkpoint = SocketQueueCheckpoint(path, b"".join(row.raw for row in remaining))
        replies: list[tuple[ReadableQueueRow, datetime, str]] = []
        for index, row in enumerate(remaining):
            if isinstance(row, QueueRowNeedsInspection):
                lines.append(f"unresolved socket queue {path}: rejected message row needs inspection; left in place")
                code = EXIT["failed"]
                continue
            entry = row.message
            if not _saved_mailbox_key(entry):
                lines.append(f"unresolved socket queue {path}: recipient identity is missing; left in place")
                code = EXIT["failed"]
                continue
            try:
                stamp = datetime.fromisoformat(entry["time"]).astimezone(timezone.utc)
            except ValueError:
                lines.append(f"unresolved socket queue {path}: unreadable time; left in place")
                code = EXIT["failed"]
                continue
            replies.append((row, stamp, _socket_recovery_id(path, index, row)))
        retry: list[tuple[ReadableQueueRow, datetime, str]] = []
        for row, stamp, identity in replies:
            entry = row.message
            outcome = outcomes.get(identity)
            metadata = as_dict(entry)
            name = socket_sender(entry["to"], metadata) or entry["to"]
            if outcome is SocketReplyOutcome.UNCONFIRMED:
                target = socket_archive_path(f"{file_name(identity)}.jsonl", row.raw)
                if not target.exists():
                    write_bytes_atomic(target, row.raw)
                finish_socket_reply(checkpoint, remaining, row,
                    f"UNCONFIRMED: stuck reply from {entry['time']} to {name} may have arrived; archived, not resent")
                code = EXIT["failed"]
            elif outcome is SocketReplyOutcome.SENT:
                finish_socket_reply(checkpoint, remaining, row, f"SENT: stuck reply from {entry['time']} to {name}",
                                    delivered=True)
            elif attempts.get(identity, 0) >= limit:
                _archive_socket_reply(checkpoint, remaining, row, identity)
            else:
                retry.append((row, stamp, identity))
        cutoff = at - timedelta(hours=24)
        if retry and len(retry) == len(remaining) and all(stamp <= cutoff for _, stamp, _ in retry):
            old_files.append((checkpoint, [stamp for _, stamp, _ in retry]))
            continue
        young: list[ReadableQueueRow] = []
        archived = False
        for row, stamp, identity in retry:
            if stamp <= cutoff:
                target = socket_archive_path(f"{file_name(identity)}.jsonl", row.raw)
                if not target.exists():
                    write_bytes_atomic(target, row.raw)
                print(f"archived expired reply from {row.message['time']} in {path}", flush=True)
                remaining.remove(row)
                archived = True
            else:
                young.append(row)
        if archived:
            checkpoint.rewrite(remaining)
        positions = {id(row): index for index, row in enumerate(remaining)}
        deliveries = [(row, _socket_recovery_id(path, positions[id(row)], row)) for row in young]
        for row, identity in deliveries:
            entry = row.message
            mailbox = _saved_claude_mailbox(entry, membership)
            if isinstance(mailbox, NoRelayReplyMailbox):
                lines.append(f"unresolved socket queue {path}: recipient identity is missing; left in place")
                code = EXIT["failed"]
                continue
            target = conversation_recipient(mailbox)
            owner = (membership.by_id(mailbox.staff_id) if isinstance(mailbox, StaffClaudeRecipient)
                     else membership.by_current_session(target.conversation))
            director = director_recipient(owner)
            with ExitStack() as delivery:
                hold = review_hold.NoDirectorPause()
                if isinstance(director, staff.StaffRow):
                    _ = delivery.enter_context(review_hold.pause_lock(director.id))
                    hold = current_director_hold(director.id)
                if director_queue_entry_blocked(entry):
                    continue
                if isinstance(hold, review_hold.DirectorPauseHold):
                    checkpoint.check_current()
                    row = checkpoint.save_identity(remaining, row, identity)
                    paused_entry = queued_pause_message(entry, identity)
                    hold.keep((paused_entry,), at.timestamp())
                    with locked():
                        settle_queue_waits_locked((entry,), owner, wait=HandoffWait.RESUME,
                                                  resume_key=hold.continuation_key, held=(paused_entry,))
                    if queued_once(entry) and entry["key"] is not None:
                        record_once(entry["key"])
                    finish_socket_reply(checkpoint, remaining, row, f"KEPT: held in {hold.path}")
                    continue
                message = Message(target.address, entry["from"], entry["summary"],
                                  f"Stuck message from {entry['time']}:\n" + entry["text"], identity,
                                  entry.get("shown_sender", entry["from"]),
                                  stamp=read_sender_stamp(entry.get("sender_native_id", "unavailable")),
                                  sent_header=queued_sent_line(entry["time"]), urgent=entry.get("urgent", False))
                plan = _claude_delivery_plan(message, mailbox, registry, records)
                if not isinstance(plan, RelayAttempt):
                    reason = plan.failure.reason if isinstance(plan, ClaudeRoutingFailed) else "no live receiver"
                    lines.append(f"unresolved socket queue {path}: {reason}; left in place")
                    code = EXIT["failed"]
                    continue
                checkpoint.check_current()
                started = now()
                append_record(STATE / "socket-recovery-attempts.jsonl",
                              SocketRecoveryAttempt(key=identity, time=started.isoformat()), durable=True)
                row = checkpoint.save_identity(remaining, row, identity)
                sender_staff_id = entry.get("sender_staff_id")
                with relay_from_staff(sender_staff_id if sender_staff_id else NoStaffSender()):
                    _, result = relay_socket(plan.message, delivery_timeout())
                transport_fault = isinstance(result, (UncertainRelayDelivery, RelayTransportFailure))
                if result.outcome != "sent" and attempts.get(identity, 0) + 1 >= limit:
                    log(message, QueuedHandoff("kept", result.detail), started)
                    _archive_socket_reply(checkpoint, remaining, row, identity)
                    continue
                if transport_fault or result.outcome == "failed":
                    if not transport_fault:
                        code = EXIT["failed"]
                    # A result lets the receiver collect the existing row after this attempt.
                    log(message, QueuedHandoff("kept", result.detail), started)
                    lines.append(f"KEPT: socket queue {path}: {result.detail}")
                    continue
                log(message, result, started)
                if result.outcome != "sent":
                    lines.append(f"FAILED: socket queue {path}: {result.detail}; kept for retry")
                    code = EXIT["failed"]
                    continue
                finish_socket_reply(checkpoint, remaining, row,
                    f"SENT: stuck reply from {entry['time']} to {socket_sender(entry['to'], as_dict(entry)) or target.address}",
                    delivered=True)
    if old_files:
        stamps = [stamp for _, file_stamps in old_files for stamp in file_stamps]
        with locked():
            for checkpoint, _ in old_files:
                checkpoint.check_current()
            print(f"archiving {len(old_files)} socket queue files: oldest {min(stamps).isoformat()},"
                  + f" newest {max(stamps).isoformat()}", flush=True)
            for checkpoint, _ in old_files:
                os.replace(checkpoint.path, socket_archive_path(checkpoint.path.name))
    return code, lines


@dataclass(frozen=True)
class CodexQueueOwner:
    thread_id: str

    @property
    def address(self) -> str:
        return CODEX_PREFIX + self.thread_id

    @property
    def conversation(self) -> str:
        return self.thread_id


@dataclass(frozen=True)
class CodexHookContext:
    event: Literal["SessionStart", "PostToolUse"]


class PendingTextFormat(Enum):
    TEXT = "text"


@dataclass(frozen=True)
class PauseQueueTransfer:
    director: staff.StaffRow
    hold: review_hold.DirectorPauseHold


def queued_text(entries: list[QueuedMessage]) -> str:
    return "\n\n".join(stamped_text(
            delivery_preview(f"Queued message {index} of {len(entries)}, from {entry['from']} at {entry['time']}:",
                             urgent=entry.get("urgent", False))
            + shown_sender_line(entry["from"], entry.get("shown_sender", entry["from"]))
            + (entry["unread_header"] if "unread_header" in entry else queued_sent_line(entry["time"])),
            "\n" + entry["text"].rstrip(), read_sender_stamp(entry.get("sender_native_id", "unavailable")),
            batch_text=entry.get("review_batch", False))
            for index, entry in enumerate(entries, 1))


def claimed_turn(value: object) -> int:
    try:
        return max(0, int(as_str(value)))
    except ValueError:
        return 0


def kept_claim_path(owner: str) -> Path:
    return STATE / "kept-claims" / (hashlib.sha256(owner.encode()).hexdigest() + ".json")


def kept_claim(owner: str) -> dict[str, str]:
    try:
        return cast(dict[str, str], json.loads(kept_claim_path(owner).read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}


_after_kept_turn: ContextVar[ExitStack | None] = ContextVar("after_kept_turn", default=None)


@contextmanager
def kept_turn(owner: str) -> Generator[bool]:
    with ExitStack() as callbacks:
        token = _after_kept_turn.set(_after_kept_turn.get() or callbacks)
        try:
            with delivery_turn(Message(owner, "", "", "", "deliver-kept", sent_header="")) as acquired:
                yield acquired
        finally:
            _after_kept_turn.reset(token)


def _pending_mailbox_matches(mailbox: ClaudeMailbox, own: str, membership: staff.StaffSnapshot) -> bool:
    if isinstance(mailbox, StaffClaudeRecipient):
        member = membership.by_current_session(own)
        return member is not None and member.id == mailbox.staff_id
    return mailbox.conversation == own


def _pending_owner_is_current(session: sessions.SessionRecord) -> bool:
    pid = session["pid"]
    started = session.get("procStart", "")
    current = unit_lookup.current_claude_record(pid, started, session["sessionId"])
    return (not isinstance(current, unit_lookup.SocketUnavailable)
            and sessions.process_start(pid) == started
            and current["messagingSocketPath"] == session["messagingSocketPath"])


def pending(to: str | CodexQueueOwner | None, *, emit: bool = False,
            output: PendingTextFormat | CodexHookContext = PendingTextFormat.TEXT) -> str:
    """Drain native session keys and the current member's fixed staff key."""
    return _pending(to, emit=emit, output=output)


def _pending(to: str | CodexQueueOwner | None, *, emit: bool = False,
             output: PendingTextFormat | CodexHookContext = PendingTextFormat.TEXT,
             transfer: PauseQueueTransfer | None = None) -> str:
    if isinstance(to, str) and to.startswith("codex:"):
        to = CodexQueueOwner(to.removeprefix("codex:"))
    membership = staff.local_snapshot() if isinstance(to, CodexQueueOwner) else staff.snapshot()
    explicit_staff = isinstance(to, str) and to.startswith("staff:")
    session: sessions.SessionRecord | None = None
    if isinstance(to, CodexQueueOwner):
        own = to.thread_id
        keys = [f"session-{own}", f"session:{own}", f"codex:{own}", own]
    else:
        records = sessions.live_sessions()
        if to is None:
            own = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
            session = next((record for record in records if own and record["sessionId"] == own), None)
            if session is None:
                raise ValueError("pending without a name runs inside a live Claude session")
        else:
            session = sessions.addressed(to, records, membership=membership)
        keys = [to] if to is not None and to.startswith(("session:", "uds:", "staff:")) else []
        own = session["sessionId"] if session is not None else ""
        if not own and to is not None and not to.startswith(("session:", "uds:")):
            member = (membership.by_id(staff.StaffId(to[6:])) if explicit_staff
                      else sessions.staff_recipient(to, membership))
            if isinstance(member, staff.StaffRow):
                own = str(member.current_session)
        if own:
            keys.append(f"session-{own}")
        if session is not None:
            keys.append(f"uds:{session['messagingSocketPath']}")
    if transfer is not None:
        own = str(transfer.director.current_session)
        keys.append(f"session-{own}")
    owner_session = to[8:] if isinstance(to, str) and to.startswith("session:") else own
    queue_owner = transfer.director if transfer is not None else membership.by_current_session(owner_session)
    if queue_owner is not None:
        keys.append(staff_queue_key(queue_owner.id))
    paths = list(dict.fromkeys(queue_path(key) for key in keys if key))
    stable_values = set(keys)
    native = to if isinstance(to, str) and to.startswith("session:") else f"session:{own}" if own else ""
    current_session = session is not None and not explicit_staff and _pending_owner_is_current(session)
    with ExitStack() as drains, ExitStack() as locks:
        mailbox = staff_queue_key(queue_owner.id) if queue_owner else native or str(to)
        if not drains.enter_context(delivery_turn(Message(mailbox, "", "", "", "pending-output", sent_header=""))):
            return ""
        hold: review_hold.DirectorPauseHold | review_hold.NoDirectorPause = review_hold.NoDirectorPause()
        director = director_recipient(queue_owner)
        automatic = isinstance(output, CodexHookContext) or to is None
        if transfer is None and not isinstance(director, staff.StaffRow):
            _ = locks.enter_context(locked())
        else:
            STATE.mkdir(parents=True, exist_ok=True)
            while True:
                if transfer is not None:
                    hold = transfer.hold
                elif isinstance(director, staff.StaffRow):
                    if automatic:
                        if not locks.enter_context(review_hold.try_pause_lock(director.id)):
                            return ""
                    else:
                        _ = locks.enter_context(review_hold.pause_lock(director.id))
                    hold = current_director_hold(director.id)
                if locks.enter_context(file_lock.exclusive(STATE / ".lock", wait=False)) is file_lock.LockResult.ACQUIRED:
                    break
                if transfer is not None:
                    raise TimeoutError("the message lock is busy during pause transfer")
                locks.close()
                if automatic:
                    return ""
                with locked():
                    pass
        entries: list[QueuedMessage] = []
        receipts: dict[int, str] = {}
        rewrites: list[tuple[Path, list[QueueRow], list[QueueRow]]] = []
        socket_outcomes: dict[str, SocketReplyOutcome] | None = None
        sent_kept_receipts: list[str] = []
        sent_kept: list[QueuedMessage] = []
        kept_states: KeyStates | None = None
        confirmed_results: set[str] = set()
        turns: dict[str, bool] = {}
        candidates = list(dict.fromkeys([*paths, *(STATE / "queue").glob("*.jsonl")]))
        for path in candidates:
            selected: list[QueuedMessage] = []
            kept: list[QueueRow] = []
            try:
                queued = result_rows_locked(path)
            except (OSError, UnicodeError):
                if path in paths:
                    raise
                continue
            identified: list[QueueRow] = []
            for index, row in enumerate(queued):
                if isinstance(row, QueueRowNeedsInspection):
                    kept.append(row)
                    identified.append(row)
                    continue
                entry = row.message
                owner = _saved_mailbox_key(entry)
                if explicit_staff:
                    matches = bool(own) and owner == to
                elif ("claude_recipient" in entry or entry["to"].startswith(("uds:", "staff:"))
                        or owner.startswith("staff:")):
                    target = _saved_claude_mailbox(entry, membership)
                    matches = (not isinstance(target, NoRelayReplyMailbox)
                               and _pending_mailbox_matches(target, own, membership))
                    if isinstance(to, CodexQueueOwner) and isinstance(target, ConversationRecipient):
                        matches = matches and "claude_recipient" not in entry and not entry["to"].startswith("uds:")
                elif entry["to"].startswith("session:"):
                    matches = bool(native) and owner == native
                elif "stable_recipient" in entry:
                    matches = bool(owner) and owner in stable_values
                else:
                    matches = path in paths
                # Only the worker release path checks the current pass under its dispatch lock.
                if matches and (entry.get("after_stop") and not result_transport(entry) or "result_pass" in entry
                                or entry["reason"] == RUN_RESULT and (not active_kept(entry) or not worker_result_unread(entry))):
                    matches = False
                if matches and (entry.get("delivered_unconfirmed") or director_queue_entry_blocked(entry)):
                    matches = False
                kept_receipt = entry.get("kept_receipt")
                if matches and entry.get("kept_after_busy"):
                    if owner not in turns:
                        turns[owner] = drains.enter_context(kept_turn(owner))
                    if not turns[owner]:
                        matches = False
                    elif kept_states is None:
                        kept_states = read_key_states(require_readable=True)
                prior = kept_states.get(kept_receipt) if kept_receipt and kept_states is not None else None
                receipt_status = kept_receipt_status(prior)
                if matches and arrival_unsaved(entry, kept_states or {}):
                    # The recipient has the message. The next delivery try saves the arrival warning.
                    matches = False
                if matches and result_transport(entry):
                    if kept_states is None:
                        kept_states = read_key_states(require_readable=True)
                    if result_closed(kept_states, entry["key"] or ""):
                        identified.append(row)
                        confirmed_results.add(required_kept_id(entry))
                        continue
                if matches and kept_receipt and receipt_status is KeptReceipt.ACCEPTED:
                    # deliver-kept sent it and stopped before it removed the entry: drop it, do not show it twice.
                    identified.append(row)
                    sent_kept_receipts.append(kept_receipt)
                    sent_kept.append(entry)
                    continue
                if matches and receipt_status is KeptReceipt.PENDING:
                    matches = False
                if matches and entry.get("kept_after_busy") and (key := entry["key"]) is not None:
                    if kept_states is None:
                        kept_states = read_key_states(require_readable=True)
                    status = kept_key_status(entry, kept_states.get(key, {"last": {}}),
                                             (*stable_values, owner, native))
                    if isinstance(status, RepeatAccepted):
                        identified.append(row)
                        sent_kept.append(entry)
                        continue
                    if isinstance(status, RepeatPending):
                        matches = False
                if matches and (entry["to"].startswith("uds:") or path.match("uds__*.sock.jsonl")):
                    if socket_outcomes is None:
                        socket_outcomes = socket_reply_outcomes()
                    outcome = socket_outcomes.get(_socket_recovery_id(path, index, row))
                    if outcome is SocketReplyOutcome.SENT:
                        identified.append(row)
                        continue
                    if outcome is SocketReplyOutcome.UNCONFIRMED:
                        matches = False
                if matches and isinstance(hold, review_hold.DirectorPauseHold):
                    receipt = _socket_recovery_id(path, index, row)
                    if entry.get("socket_recovery") != receipt:
                        entry = entry.copy()
                        entry["socket_recovery"] = receipt
                        row = _new_queue_row(entry)
                    receipts[id(entry)] = receipt
                identified.append(row)
                if matches:
                    selected.append(entry)
                else:
                    kept.append(row)
            if len(kept) < len(queued):
                if identified != queued:
                    _rewrite_queue(path, identified)
                entries.extend(selected)
                rewrites.append((path, identified, kept))
        if (isinstance(hold, review_hold.NoDirectorPause)
                and not isinstance(to, CodexQueueOwner) and not explicit_staff
                and any("claude_recipient" in entry or entry["to"].startswith("uds:") for entry in entries)
                and not current_session):
            return ""
        entries.sort(key=lambda entry: entry["time"])
        outcomes: dict[str, tuple[str, str]] = {}
        newest: dict[tuple[str, str | PushIdentity], QueuedMessage] = {}
        unkeyed_or_legacy: list[QueuedMessage] = []
        for entry in entries:
            owner = _saved_mailbox_key(entry) if "stable_recipient" in entry or "claude_recipient" in entry else ""
            key = entry["key"]
            if queued_once(entry):
                owner = "once"
            if owner and key is not None:
                push = queued_push_identity(entry)
                group = (owner, key if push.question is None else push)
                previous = newest.get(group)
                if (previous is None
                        or "send_order" not in previous and "send_order" not in entry
                        or "send_order" in entry and _queued_not_newer(previous, QueueOrder(entry["send_order"]))):
                    newest[group] = entry
                    displaced = previous
                else:
                    displaced = entry
                if displaced is not None and "kept_id" in displaced:
                    outcomes[displaced["kept_id"]] = ("removed", "a newer queued copy has the same key")
            else:
                unkeyed_or_legacy.append(entry)
        entries = sorted([*unkeyed_or_legacy, *newest.values()], key=lambda entry: entry["time"])
        if isinstance(hold, review_hold.DirectorPauseHold):
            held: list[review_hold.PauseHeldMessage] = []
            allowed: list[QueuedMessage] = []
            for entry in entries:
                if (entry["from"] == "shutdown" and entry["summary"] == "agents lifecycle"
                        and entry["text"] == review_hold.PAUSE_NOTICE):
                    if transfer is None:
                        allowed.append(entry)
                    elif "kept_id" in entry:
                        outcomes[entry["kept_id"]] = ("removed", "the pause transfer replaced the notice")
                    continue
                held.append(queued_pause_message(entry, receipts[id(entry)]))
                if "kept_id" in entry:
                    outcomes[entry["kept_id"]] = ("paused", "the pause file holds the message")
            hold.keep(tuple(held), now().timestamp())
            for entry in entries:
                if result_transport(entry) and entry not in allowed:
                    confirm_result_transport_locked(entry)
                    confirmed_results.add(required_kept_id(entry))
            settle_queue_waits_locked(entries, queue_owner, wait=HandoffWait.RESUME,
                                      resume_key=hold.continuation_key, held=held)
            record_once_locked(entry["key"] for entry in entries
                               if entry["key"] is not None and queued_once(entry))
            entries = allowed
        text = queued_text(entries)
        record_once_locked(entry["key"] for entry in entries if entry["key"] is not None and queued_once(entry))
        if emit and text:
            rendered = (json.dumps({"hookSpecificOutput": {"hookEventName": output.event, "additionalContext": text}})
                        if isinstance(output, CodexHookContext) else text)
            locks.close()
            print(rendered, flush=True)
            _ = locks.enter_context(locked())
        mark_notices_delivered_locked(entries)
        for entry in entries:
            if result_transport(entry):
                confirm_result_transport_locked(entry)
                confirmed_results.add(required_kept_id(entry))
            if (batch_key := entry["key"]) and batch_key.startswith("producer-batch:"):
                review_hold.batch_event(STATE, batch_key, "queue", entry["to"])
        settle_queue_waits_locked([*entries, *sent_kept], queue_owner)
        for path, original, kept in rewrites:
            removed = {item.message.get("kept_id") for item in original if isinstance(item, ReadableQueueRow)
                       and result_message(item.message) and item not in kept}
            consumed_rows = original
            if emit and text or removed:
                # Match mutable results by ID. Preserve concurrent writes to all other rows.
                consumed = Counter(row.raw for row in original) - Counter(row.raw for row in kept)
                consumed_rows = result_rows_locked(path)
                kept = []
                for row in consumed_rows:
                    if isinstance(row, ReadableQueueRow) and row.message.get("kept_id") in removed:
                        if required_kept_id(row.message) in confirmed_results:
                            continue
                        mailbox = _saved_mailbox_key(row.message)
                        if unit_result(row.message, membership.by_id(staff.StaffId(mailbox.removeprefix(STAFF_PREFIX)))):
                            close_unit_result_locked(row.message)
                            continue
                        # The timer can stop the tries during the print. The director still needs the result.
                        if row.message.get("director_delivery") == "pending" or row.message.get("duty_due"):
                            if worker_result_unread(row.message):
                                row.message["worker_delivery"] = "consumed"
                                _ = row.message.pop("kept_after_busy", None)
                            kept.append(_new_queue_row(row.message))
                    elif consumed[row.raw]:
                        consumed[row.raw] -= 1
                    else:
                        kept.append(row)
            _rewrite_queue(path, kept)
            remaining = {id(row) for row in kept}
            for row in consumed_rows:
                if id(row) not in remaining and isinstance(row, ReadableQueueRow):
                    event, detail = outcomes.get(row.message.get("kept_id", ""),
                                                 ("delivered", "pending queue read or prior receipt"))
                    log_kept_locked(row.message, event, detail)
        _forget_kept_receipts_locked(sent_kept_receipts)
        return text


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------


def _recipient_roster_problems(
    to: str, problems: list[str], observed: roster.Roster, membership: staff.StaffSnapshot,
) -> list[str]:
    """Use staff identities for anomalies and text for diagnostics without typed owners."""
    member = resolve_staff_recipient(to, membership, observed=observed.entries)
    references = {to, to.split(":", 1)[-1]}
    if isinstance(member, staff.StaffRow):
        references.update((member.name, str(member.id), str(member.current_session)))
    typed: dict[str, bool] = {}
    for anomaly in observed.row_anomalies:
        owner = anomaly.row
        matches = (owner.id == member.id if isinstance(member, staff.StaffRow)
                   else to.casefold() in (owner.name.casefold(), owner.id, owner.current_session,
                                          f"session:{owner.current_session}", f"codex:{owner.current_session}"))
        for text in (anomaly.diagnostic, f"warning: {anomaly.diagnostic}"):
            typed[text] = typed.get(text, False) or matches
    related: list[str] = []
    for problem in problems:
        if problem in typed:
            matches = typed[problem]
        else:
            matches = any(reference and re.search(
                rf"(?<![\w-]){re.escape(reference)}(?![\w-])", problem, re.IGNORECASE)
                for reference in references)
        if matches:
            related.append(problem)
    return related


def _print_roster_problems(
    to: str, problems: list[str], observed: roster.Roster, membership: staff.StaffSnapshot,
) -> None:
    related = _recipient_roster_problems(to, problems, observed, membership)
    for problem in related:
        print(f"send.py: roster: {problem}", file=sys.stderr)
    omitted = len(problems) - len(related)
    if omitted:
        print(f"send.py: roster problems omitted: {omitted}; "
              + "run ~/.claude/scripts/lib/py ~/.claude/scripts/message/roster.py", file=sys.stderr)


def _messageable_recipient(entry: roster.RosterEntry) -> SessionRecipient:
    from scripts.message import roster

    if not isinstance(entry.reach, roster.Messageable):
        raise AssertionError("a messageable recipient needs an address")
    address = entry.reach.address
    if address.startswith("codex:"):
        if isinstance(entry.pane, HerdrPlace):
            return CodexPaneRecipient(address, entry.pane, address.removeprefix("codex:"))
        if not isinstance(entry.daemon, codex_daemon.CodexDaemon):
            usage_error(f"{address} has no owning Codex daemon")
        return CodexSessionRecipient(
            address,
            address.removeprefix("codex:"),
            entry.name,
            entry.daemon,
        )
    return ClaudeRecipient(address)


def _cannot_receive_message(entry: roster.RosterEntry) -> NoReturn:
    from scripts.message import roster

    usage_error(roster.cannot_receive_message_text(entry))


def _ambiguous_name(name: str, entries: list[roster.RosterEntry]) -> NoReturn:
    from scripts.message import roster

    lines = [f"{name} matches {len(entries)} sessions:"]
    for entry in entries:
        recipient = (
            f"--to {entry.reach.address}"
            if isinstance(entry.reach, roster.Addressable)
            else f"(cannot take messages: {entry.reach.reason})"
        )
        account = f", {entry.account.label}" if isinstance(entry.account, roster.AccountLabel) else ""
        owner = (f", {entry.daemon.home}" if isinstance(entry.daemon, codex_daemon.CodexDaemon) else "")
        lines.append(f"  {recipient} ({entry.role}{account}{owner})")
    reason = "\n".join(lines)
    print(f"send.py: {reason}", file=sys.stderr)
    raise RecipientNameAmbiguous(reason)


def _sender_staff_row(membership: staff.StaffSnapshot) -> staff.StaffRow | NoStaffSender:
    from scripts.message import roster

    sender = roster.sender_identity(os.environ)
    identity = (sender.thread_id if isinstance(sender, roster.CodexThread)
                else sender.session_id if isinstance(sender, roster.ClaudeSession) else "")
    member = membership.by_current_session(identity)
    return member if member is not None else NoStaffSender()


def resolve_staff_recipient(
    target: str, membership: staff.StaffSnapshot, *, records: tuple[sessions.SessionRecord, ...] | list[sessions.SessionRecord] = (),
    observed: tuple[roster.RosterEntry, ...] | list[roster.RosterEntry] = (),
) -> staff.StaffRow | NoStaffRecipient | RecipientLookupFailed:
    """Select a staff recipient, including its unit form."""
    return _staff_recipient_match(target, membership, records=records, observed=observed, allow_unit_form=True)


def staff_named(name: str, membership: staff.StaffSnapshot) -> staff.StaffRow | sessions.StaffNameMissing:
    """Expose the shared staff lookup to native session lookup."""
    member = _staff_recipient_match(name, membership, allow_unit_form=True, include_retired_names=False)
    if isinstance(member, RecipientLookupFailed):
        raise ValueError(member.reason)
    return member if isinstance(member, staff.StaffRow) else sessions.StaffNameMissing(name)


def _conversation_staff_owner(conversation: str, membership: staff.StaffSnapshot) -> staff.StaffRow | None:
    return membership.by_current_session(conversation) or next(
        (row for row in membership.retired_producers if row.current_session == conversation), None)


def _checked_staff_recipient(target: str, member: staff.StaffRow | None
                             ) -> staff.StaffRow | NoStaffRecipient | RecipientLookupFailed:
    if member is not None and member.awaits_legacy_removal:
        return RecipientLookupFailed(f"{target}: {member.name} is a retired producer")
    return member or NoStaffRecipient()


def _staff_recipient_match(
    target: str, membership: staff.StaffSnapshot, *, records: tuple[sessions.SessionRecord, ...] | list[sessions.SessionRecord] = (),
    observed: tuple[roster.RosterEntry, ...] | list[roster.RosterEntry] = (), allow_unit_form: bool = False,
    include_retired_names: bool = True,
) -> staff.StaffRow | NoStaffRecipient | RecipientLookupFailed:
    """Match staff references and resolve unit aliases when requested."""
    from scripts.message import roster

    if target.startswith(STAFF_PREFIX):
        return _checked_staff_recipient(target, membership.by_id(staff.StaffId(target.removeprefix(STAFF_PREFIX))))
    if target.startswith(SESSION_PREFIX):
        conversation = target.removeprefix(SESSION_PREFIX)
        owner = _conversation_staff_owner(conversation, membership) or membership.session_alias(conversation)
        return _checked_staff_recipient(target, owner)
    reference = target
    if target.startswith(WORKER_PREFIX):
        for entry in observed:
            if isinstance(entry.reach, roster.Messageable) and entry.reach.address == target:
                if isinstance(entry.thread, roster.CodexThread):
                    reference = entry.thread.thread_id
                elif isinstance(entry.session, roster.ClaudeSession):
                    reference = entry.session.session_id
        if reference == target:
            path = target.removeprefix(WORKER_PREFIX)
            if len(path.split("/")) == 2:
                sender = _sender_staff_row(membership)
                ancestor = sender if isinstance(sender, staff.StaffRow) else None
                while ancestor is not None and base_kind(ancestor.kind) != "showrunner":
                    ancestor = membership.parent_of(ancestor)
                if ancestor is not None and path.split("/", 1)[0] != ancestor.name:
                    path = f"{ancestor.name}/{path}"
            member = membership.by_path(path)
            if member is not None and base_kind(member.kind) == "worker":
                return member
    if target.startswith(SOCKET_PREFIX):
        record = next((record for record in records
                       if f"uds:{record['messagingSocketPath']}" == target), None)
        if record is not None:
            return _checked_staff_recipient(target, _conversation_staff_owner(record["sessionId"], membership))
        reference = socket_sender(target, {})
    elif target.startswith(CODEX_PREFIX):
        reference = target.removeprefix(CODEX_PREFIX)
        native = membership.by_current_session(reference)
        if (native is not None and is_test_kind(native.kind)
                and not isinstance(staff.resolve_owner(membership, native.id), staff.LegacyOwner)):
            return _checked_staff_recipient(target, native)
        fixed = membership.by_id(staff.StaffId(reference))
        if (fixed is not None and is_test_kind(fixed.kind)
                and not isinstance(staff.resolve_owner(membership, fixed.id), staff.LegacyOwner)):
            return NoStaffRecipient()
    identity = staff.StaffId(reference)
    member = membership.rows_by_id.get(identity) or membership.by_current_session(reference)
    if member is not None:
        return member
    if target.startswith((CODEX_PREFIX, WORKER_PREFIX)) or not reference:
        return _checked_staff_recipient(target, membership.by_id(identity)) if reference else NoStaffRecipient()

    def normalized_name(value: str) -> str:
        try:
            return unit_names.name(value).casefold()
        except unit_names.BadName:
            return value.casefold()

    def name_chain(candidate: staff.StaffRow) -> list[str]:
        chain = [candidate.name]
        parent = candidate
        visited = {candidate.id}
        while base_kind(parent.kind) != "showrunner" and isinstance(parent.parent, staff.ReportsTo):
            ancestor = membership.by_id(parent.parent.id)
            if ancestor is None or ancestor.id in visited:
                break
            visited.add(ancestor.id)
            chain.insert(0, ancestor.name)
            parent = ancestor
        return chain

    normalized = "/".join(normalized_name(part) for part in reference.split("/"))
    matches: dict[staff.StaffId, staff.StaffRow] = {}
    paths: dict[staff.StaffId, str] = {}

    def match_names(candidates: tuple[staff.StaffRow, ...]) -> None:
        for candidate in candidates:
            chain = name_chain(candidate)
            path = "/".join(chain)
            canonical = "/".join(normalized_name(part) for part in chain)
            short = normalized_name(candidate.name)
            if normalized == canonical or ("/" not in normalized and normalized == short):
                matches[candidate.id] = candidate
                paths[candidate.id] = path

    match_names(tuple(row for row in membership.rows if not row.awaits_legacy_removal))
    # Each unit form ends in "-unit"; other references skip the costly copies import.
    if allow_unit_form and not matches and normalized.endswith("-unit"):
        from scripts.copies import copies

        for candidate in membership.find(kind="unit"):
            short = normalized_name(copies.unit_owner(candidate.name))
            if short != normalized.rsplit("/", 1)[-1]:
                continue
            chain = name_chain(candidate)
            path = "/".join(chain)
            chain[-1] = short
            canonical = "/".join(normalized_name(part) for part in chain)
            if normalized == canonical or ("/" not in normalized and normalized == short):
                matches[candidate.id] = candidate
                paths[candidate.id] = path
    if not matches:
        retired_id = membership.by_id(identity)
        if retired_id is not None:
            return _checked_staff_recipient(target, retired_id)
        if include_retired_names:
            match_names(membership.retired_producers)
    foreign_workers_only = False
    if "/" not in normalized and matches and all(base_kind(row.kind) == "worker" for row in matches.values()):
        sender = _sender_staff_row(membership)
        unit = sender if isinstance(sender, staff.StaffRow) else None
        if unit is not None and base_kind(unit.kind) == "worker":
            unit = membership.parent_of(unit)
        if unit is not None and base_kind(unit.kind) == "unit":
            own_workers = {key: row for key, row in matches.items() if row.parent == staff.ReportsTo(unit.id)}
            if own_workers:
                matches = own_workers
            else:
                foreign_workers_only = True
    if len(matches) == 1 and not foreign_workers_only:
        return _checked_staff_recipient(target, next(iter(matches.values())))
    if matches:
        details: list[str] = []
        for row in matches.values():
            addresses = ", ".join(dict.fromkeys(
                entry.reach.address for entry in _staff_transport_matches(row, list(observed))
                if isinstance(entry.reach, roster.Addressable))) or f"session:{row.current_session}"
            details.append(f"{paths[row.id]} (--to staff:{row.id}, {addresses})")
        return AmbiguousStaffName(f"ambiguous staff row for {target!r}: {', '.join(details)}")
    return NoStaffRecipient()


def _staff_transport_matches(member: staff.StaffRow, entries: list[roster.RosterEntry]) -> list[roster.RosterEntry]:
    from scripts.message import roster

    return [entry for entry in entries if (
        isinstance(entry.session, roster.ClaudeSession) and entry.session.session_id == member.current_session
        or isinstance(entry.thread, roster.CodexThread) and entry.thread.thread_id == member.current_session
        or isinstance(entry.reach, roster.Messageable)
        and entry.reach.address in (f"session:{member.current_session}", f"codex:{member.current_session}", member.current_session)
    )]


def _native_address_matches(to: str, entries: list[roster.RosterEntry]) -> list[roster.RosterEntry]:
    from scripts.message import roster

    if to.startswith(("session:", "worker:", "codex:")):
        return [entry for entry in entries if (
            isinstance(entry.reach, roster.Addressable) and entry.reach.address == to
            or to.startswith("session:") and isinstance(entry.session, roster.ClaudeSession)
            and to == f"session:{entry.session.session_id}"
            or to.startswith("session:") and isinstance(entry.thread, roster.CodexThread)
            and to == f"session:{entry.thread.thread_id}"
        )]
    return []


def _registry_name_matches(to: str, entries: list[roster.RosterEntry]) -> list[roster.RosterEntry]:
    from scripts.message import roster

    if to.startswith(("session:", "worker:", "codex:", "uds:")):
        return []
    return [entry for entry in entries
            if entry.kind == "claude" and entry.role in ("producer", "session", "freestanding")
            and isinstance(entry.registry_name, roster.RegistryName)
            and entry.registry_name.value.casefold() == to.casefold()]


def _matched_recipient(
    to: str, matches: list[roster.RosterEntry], destination: LocalOnly | NamedMachine,
    *, roster_worker: bool = False,
) -> SessionRecipient | RemoteDelivery | RecipientLookupFailed:
    from scripts.message import roster

    matches = [row for row in matches if not isinstance(row.reach, roster.WaitingForCodexClient)]
    if not matches:
        if isinstance(destination, NamedMachine):
            return RemoteDelivery(destination.host, to)
        return CodexClientAbsent(f"{to} waits for a Codex client", temporary=True)
    entry = matches[0]
    if len(matches) > 1:
        if (not isinstance(entry.reach, roster.Messageable)
                or any(row.reach != entry.reach for row in matches)):
            _ambiguous_name(to, matches)
        entry = next((row for row in matches if isinstance(row.daemon, codex_daemon.CodexDaemon)), entry)
    if isinstance(entry.reach, roster.CannotReceiveMessages):
        _cannot_receive_message(entry)
    if roster_worker and to.startswith(WORKER_PREFIX):
        return _roster_worker_recipient(entry)
    if isinstance(entry.thread, roster.CodexThread) and to == f"session:{entry.thread.thread_id}":
        if isinstance(destination, NamedMachine):
            return RemoteDelivery(destination.host, f"codex:{entry.thread.thread_id}")
        if isinstance(entry.pane, HerdrPlace):
            return CodexPaneRecipient(f"codex:{entry.thread.thread_id}", entry.pane, entry.thread.thread_id)
    if isinstance(destination, NamedMachine):
        if isinstance(entry.session, roster.ClaudeSession) and (to.startswith("session:")
                or entry.reach.address.startswith(("uds:", "session:"))):
            return RemoteDelivery(destination.host, f"session:{entry.session.session_id}", selected_conversation=True)
        return RemoteDelivery(destination.host, entry.reach.address)
    return _messageable_recipient(entry)


def _roster_worker_recipient(entry: roster.RosterEntry) -> SessionRecipient | RecipientLookupFailed:
    from scripts.herdr import herdr
    from scripts.message import roster

    status, _, pane_id = entry.status.partition("; pane ")
    if (entry.role not in ("worker", "test_worker") or roster.is_closed_worker(entry)
            or status not in ("running", "working", "idle", "done", "unknown")):
        return RecipientLookupFailed(f"{entry.name}: the roster does not verify a running worker")
    if address := roster.native_session_address(entry):
        return ClaudeRecipient(address)
    if isinstance(entry.thread, roster.CodexThread) and entry.thread.thread_id:
        address = f"codex:{entry.thread.thread_id}"
        pane = entry.pane
        if pane_id and isinstance(pane, roster.NoHerdrPane) and isinstance(entry.daemon, roster.NotDaemonSession):
            # The roster reports worker panes in the shared herdr session.
            pane = HerdrPlace(herdr.shared_session(), pane_id)
        if isinstance(pane, HerdrPlace) or isinstance(entry.daemon, codex_daemon.CodexDaemon):
            return _messageable_recipient(replace(entry, reach=roster.Messageable(address), pane=pane))
    return RecipientLookupFailed(f"{entry.name}: the roster does not verify a native delivery route")


def _closed_codex_worker(entry: roster.RosterEntry) -> bool:
    from scripts.message import roster

    return isinstance(entry.thread, roster.CodexThread) and roster.is_closed_or_stopped_worker(entry)


@overload
def matching_recipients(
    to: str, scope: LocalOnly | LocalThenPeer, observed: roster.Roster, *,
    membership: staff.StaffSnapshot | None = None, skip_closed: Literal[False] = False,
) -> RecipientMatches | LocalRosterIncomplete | RecipientSearchFailed: ...


@overload
def matching_recipients(
    to: str, scope: LocalOnly | LocalThenPeer, observed: roster.Roster, *,
    membership: staff.StaffSnapshot | None = None, skip_closed: bool,
) -> RecipientMatches | LocalRosterIncomplete | RecipientSearchFailed | RecipientClosed | RecipientAbsent: ...


def matching_recipients(
    to: str, scope: LocalOnly | LocalThenPeer, observed: roster.Roster, *,
    membership: staff.StaffSnapshot | None = None, skip_closed: bool = False,
) -> RecipientMatches | LocalRosterIncomplete | RecipientSearchFailed | RecipientClosed | RecipientAbsent:
    """Find routes here and check the peer when there is no usable local match."""
    from scripts.message import roster

    membership = staff.snapshot() if membership is None else membership
    native = to.startswith("session:")
    member = NoStaffRecipient() if native else _staff_recipient_match(to, membership, observed=observed.entries)
    if isinstance(member, RecipientLookupFailed):
        return RecipientSearchFailed(member.reason, [member.reason])
    staff_alias = (resolve_staff_recipient(to, membership, observed=observed.entries)
                   if isinstance(member, NoStaffRecipient) and not native else member)
    if isinstance(staff_alias, RecipientLookupFailed):
        return RecipientSearchFailed(staff_alias.reason, [staff_alias.reason])
    if isinstance(member, staff.StaffRow):
        for anomaly in observed.row_anomalies:
            if anomaly.row.id == member.id:
                return RecipientSearchFailed(anomaly.diagnostic, observed.lookup_diagnostics)
    thread = roster.CodexThread(to[6:]) if skip_closed and to.startswith("codex:") else roster.NoCodexThread()

    def matches_in(entries: list[roster.RosterEntry], owner: staff.StaffRow | NoStaffRecipient) -> list[roster.RosterEntry]:
        if isinstance(thread, roster.CodexThread):
            matches = [entry for entry in entries if entry.thread == thread]
            return [entry for entry in matches if not _closed_codex_worker(entry)] or matches
        if isinstance(owner, staff.StaffRow):
            return _staff_transport_matches(owner, entries)
        return (_native_address_matches(to, entries)
                or (_registry_name_matches(to, entries) if isinstance(staff_alias, NoStaffRecipient) else []))

    def all_closed(matches: list[roster.RosterEntry]) -> bool:
        return isinstance(thread, roster.CodexThread) and bool(matches) and all(_closed_codex_worker(entry) for entry in matches)

    def resolved(matches: list[roster.RosterEntry], destination: LocalOnly | NamedMachine,
                 *sources: roster.Roster) -> RecipientMatches | RecipientSearchFailed | RecipientClosed | RecipientAbsent:
        problems = [problem for source in sources for problem in source.lookup_diagnostics]
        if isinstance(thread, roster.CodexThread) and not matches:
            if any(source.problems for source in sources) or _recipient_roster_problems(to, problems, observed, membership):
                return RecipientSearchFailed(f"recipient lookup failed for {to!r}", problems)
            if any(entry.kind == "codex" and isinstance(entry.thread, roster.NoCodexThread)
                   for source in sources for entry in source.entries):
                return RecipientSearchFailed(f"cannot prove absence of {to}: a Codex thread identity is unknown", problems)
            return RecipientAbsent(to)
        if all_closed(matches):
            related = _recipient_roster_problems(to, problems, observed, membership)
            failures: list[str] = []
            for problem in problems:
                diagnostic = problem.removeprefix(f"{destination.host}: ") if isinstance(destination, NamedMachine) else problem
                if diagnostic.startswith("Claude session records:"):
                    continue
                if problem in related or diagnostic.startswith((
                        "Codex daemon ", "Codex daemon:", "staff membership:", "pane workers:",
                        "herdr session", "not reached:")):
                    failures.append(problem)
            if failures:
                return RecipientSearchFailed("; ".join(failures), problems)
            return RecipientClosed(to)
        if (isinstance(thread, roster.CodexThread) and matches
                and all(isinstance(entry.reach, roster.CannotReceiveMessages) for entry in matches)):
            return RecipientSearchFailed("; ".join(entry.status for entry in matches), problems)
        return RecipientMatches(matches, destination, problems)

    local = matches_in(observed.entries, member)
    if (local and not all_closed(local)) or isinstance(scope, LocalOnly):
        return resolved(local, LocalOnly(), observed)
    addressed = to.startswith(("session:", "worker:", "codex:"))
    if observed.problems and not addressed:
        if isinstance(member, staff.StaffRow):
            peer = roster.peer_roster(os.environ, roster.peer_authority(membership))
            matches = _staff_transport_matches(member, peer.entries)
            if matches:
                return resolved(matches, NamedMachine(roster.remote.other_machine()), observed, peer)
        return LocalRosterIncomplete(observed.lookup_diagnostics)
    peer = roster.peer_roster(os.environ, roster.peer_authority(membership))
    if (isinstance(member, staff.StaffRow) and isinstance(thread, roster.NoCodexThread)
            and any(isinstance(problem, roster.PeerNotReachedProblem) for problem in peer.problems)
            and _on_this_machine(member, membership)):
        # The peer did not answer and the staff record puts this member here, so this machine's roster answers.
        return resolved(local, LocalOnly(), observed)
    problems = [*observed.lookup_diagnostics, *peer.lookup_diagnostics]
    member = NoStaffRecipient() if native else _staff_recipient_match(to, membership, observed=[*observed.entries, *peer.entries])
    if isinstance(member, RecipientLookupFailed):
        return RecipientSearchFailed(member.reason, [*problems, member.reason])
    if isinstance(member, staff.StaffRow) and isinstance(thread, roster.NoCodexThread):
        local = matches_in(observed.entries, member)
        if local:
            return RecipientMatches(local, LocalOnly(), problems)
    matches = matches_in(peer.entries, member)
    if not matches and not local and peer.problems:
        return RecipientSearchFailed("; ".join(peer.problems), problems)
    return resolved(matches or local, NamedMachine(roster.remote.other_machine()), observed, peer)


def _on_this_machine(member: staff.StaffRow, membership: staff.StaffSnapshot) -> bool:
    machine = staff.member_machine(member)
    if machine:
        return staff.worktree_host(machine) == staff.worktree_host(machine_routes.local_machine())
    return _local_worker(member, membership)


def _local_worker(member: staff.StaffRow, membership: staff.StaffSnapshot) -> bool:
    if base_kind(member.kind) != "worker":
        return False
    holder = membership.parent_of(member)
    return holder is not None and (isinstance(holder.worktree, staff.WorktreeUnfilled)
                                   or holder.worktree.machine == machine_routes.local_machine())


def _peer_has_live_session(host: str, address: str) -> bool:
    """Check one session in the peer registry without sending or queueing a message."""
    command = ["ssh", "-o", "BatchMode=yes", host,
               '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/message/sessions.py" id ' + shlex.quote(address)]
    try:
        reply = subprocess.run(command, input="", capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return reply.returncode == 0 and reply.stdout.strip() == address.removeprefix(SESSION_PREFIX)


def _new_name(former: str, membership: staff.StaffSnapshot) -> str:
    """Give the current name of the only staff row with this former name, or no text."""
    renamed = [row for row in membership.rows if former in row.former_names]
    return renamed[0].name if len(renamed) == 1 else ""


def resolve_recipient(
    target: str | FixedStaffLookup, scope: RecipientResolutionScope, observed: roster.Roster, *,
    membership: staff.StaffSnapshot | None = None, records: list[sessions.SessionRecord] | None = None,
    skip_closed: bool = False, roster_worker: bool = False,
) -> DeliveryRoute:
    """Resolve locally first and require a current staff row for a fixed staff lookup."""
    from scripts.message import roster

    membership = staff.snapshot() if membership is None else membership
    # _send resolves member aliases before it selects the mailbox. Preserve the selected conversation here.
    to = target.to if isinstance(target, FixedStaffLookup) else target
    fixed_member = target.member(membership) if isinstance(target, FixedStaffLookup) else NoStaffRecipient()
    if isinstance(fixed_member, RecipientLookupFailed):
        usage_error(fixed_member.reason)
    problems = observed.lookup_diagnostics
    native = not isinstance(target, FixedStaffLookup) and to.startswith("session:")
    check_closed = skip_closed and to.startswith("codex:")

    def lookup() -> DeliveryRoute:
        nonlocal problems
        if native and isinstance(scope, NamedMachine):
            return RemoteDelivery(scope.host, to, selected_conversation=True)
        if not isinstance(target, FixedStaffLookup) and to.startswith("uds:"):
            socket_records = sessions.live_sessions() if records is None else records
            return socket_recipient(to, socket_records, membership)
        member = (fixed_member if native or isinstance(fixed_member, staff.StaffRow)
                  else _staff_recipient_match(to, membership, observed=observed.entries))
        if isinstance(member, RecipientLookupFailed):
            usage_error(member.reason)
        if (not check_closed and not isinstance(scope, NamedMachine)
                and isinstance(member, staff.StaffRow) and _local_worker(member, membership)):
            return PaneWorkerRecipient(member)
        if isinstance(member, staff.StaffRow):
            for anomaly in observed.row_anomalies:
                if anomaly.row.id == member.id:
                    if check_closed:
                        return RecipientLookupFailed(anomaly.diagnostic)
                    usage_error(anomaly.diagnostic)
        if isinstance(scope, NamedMachine):
            return RemoteDelivery(scope.host, (f"codex:{member.current_session}" if to.startswith("codex:")
                                              else to if to.startswith("worker:") else staff_queue_key(member.id))
                                  if isinstance(member, staff.StaffRow) else to)
        director = director_recipient(
            membership.by_current_session(to.removeprefix(SESSION_PREFIX)) if native
            else member if isinstance(member, staff.StaffRow) else None)
        director_hold = (review_hold.director_pause(director, directory=STATE)
                         if isinstance(director, staff.StaffRow) else review_hold.NoDirectorPause())
        if isinstance(director, staff.StaffRow) and isinstance(director_hold, review_hold.DirectorPauseHold):
            host = staff.member_machine(director)
            if host and host != machine_routes.local_machine():
                peer = machine_routes.machine_alias(host)
                if isinstance(scope, LocalThenPeer) and isinstance(peer, machine_routes.MachineAlias):
                    return RemoteDelivery(peer.alias, to if native else staff_queue_key(director.id),
                                          selected_conversation=native)
        if to.startswith("codex:"):
            thread_id = to.removeprefix("codex:")
            if not thread_id:
                usage_error("codex: needs a thread id")
        if isinstance(member, NoStaffRecipient) and not native:
            fallback = resolve_staff_recipient(to, membership, observed=observed.entries)
            if isinstance(fallback, RecipientLookupFailed):
                usage_error(fallback.reason)
            if isinstance(fallback, staff.StaffRow):
                return resolve_recipient(str(fallback.id), scope, observed, membership=membership, records=records)
        new_name = _new_name(to, membership) if isinstance(member, NoStaffRecipient) else ""
        if new_name:
            local = matching_recipients(to, LocalOnly(), observed, membership=membership)
            if not isinstance(local, RecipientMatches) or not local.entries:
                # The staff record decides without the peer, also when a session there can still show the old name.
                reason = f"{to} is now {new_name}; send to {new_name}"
                print(f"send.py: {reason}", file=sys.stderr)
                raise RecipientNameMissing(reason)
        resolution_scope = LocalOnly() if native and sessions.addressed(to, records or []) is not None else scope
        result = matching_recipients(to, resolution_scope, observed, membership=membership, skip_closed=check_closed)
        if isinstance(result, (RecipientClosed, RecipientAbsent)):
            return result
        problems = result.problems
        ordinary_staff = not isinstance(target, FixedStaffLookup) and not to.startswith(("codex:", "worker:"))
        if isinstance(result, RecipientMatches) and result.entries:
            if check_closed and len(result.entries) == 1:
                entry = result.entries[0]
                if isinstance(entry.reach, roster.Messageable):
                    if isinstance(result.destination, NamedMachine):
                        return RemoteDelivery(result.destination.host, to)
                    if (entry.reach.address.startswith("worker:") and isinstance(member, staff.StaffRow)
                            and base_kind(member.kind) == "worker"):
                        return PaneWorkerRecipient(member)
            if (isinstance(director, staff.StaffRow) and isinstance(director_hold, review_hold.DirectorPauseHold)
                    and len(result.entries) == 1 and isinstance(result.entries[0].reach, roster.CannotReceiveMessages)):
                if isinstance(result.destination, NamedMachine):
                    return RemoteDelivery(result.destination.host, to if native else staff_queue_key(director.id),
                                          selected_conversation=native)
                return RecipientLookupFailed(result.entries[0].reach.reason)
            if ordinary_staff and isinstance(member, staff.StaffRow) and len(result.entries) == 1:
                entry = result.entries[0]
                if entry.kind == "claude" and isinstance(entry.reach, roster.CannotReceiveMessages):
                    if isinstance(result.destination, NamedMachine):
                        return RemoteDelivery(result.destination.host, staff_queue_key(member.id))
                    return ClaudeRecipient(f"session:{member.current_session}")
            route = _matched_recipient(to, result.entries, result.destination, roster_worker=roster_worker)
            if (isinstance(route, RemoteDelivery) and route.selected_conversation
                    and isinstance(member, staff.StaffRow)):
                return RemoteDelivery(route.host, staff_queue_key(member.id))
            return route
        if native and isinstance(resolution_scope, LocalThenPeer) and (
                observed.problems or isinstance(result, RecipientSearchFailed)):
            here = machines.this_machine()
            for workstation in machines.workstations():
                if workstation.alias != here and _peer_has_live_session(workstation.alias, to):
                    return RemoteDelivery(workstation.alias, to, selected_conversation=True)
        if isinstance(result, LocalRosterIncomplete) and not (ordinary_staff and isinstance(member, staff.StaffRow)):
            usage_error(f"absence of {to} here is not proven; use an address or --machine")
        if isinstance(result, RecipientSearchFailed):
            related = _recipient_roster_problems(to, problems, observed, membership)
            reason = (f"recipient lookup failed for {to!r}"
                      if any(problem in result.reason for problem in problems if problem not in related)
                      else result.reason)
            return RecipientLookupFailed(reason, temporary=True)
        if to.startswith("worker:"):
            reason = f"no roster session has address {to}"
            if isinstance(member, NoStaffRecipient):
                print(f"send.py: {reason}", file=sys.stderr)
                raise RecipientNameMissing(reason)
            usage_error(reason)
        if to.startswith("codex:"):
            from scripts.whoami.agent_accounts import codex_home_display

            checked = ", ".join(codex_home_display(daemon.home) for daemon in codex_daemon.daemons(os.environ))
            thread_id = to.removeprefix(CODEX_PREFIX)
            reason = f"no live Codex daemon has thread {thread_id} loaded; checked {checked}"
            if (isinstance(member, NoStaffRecipient) and not problems and not any(
                    isinstance(entry.thread, roster.CodexThread) and entry.thread.thread_id == thread_id
                    for entry in observed.entries)):
                print(f"send.py: {reason}", file=sys.stderr)
                raise RecipientNameMissing(reason)
            return RecipientLookupFailed(reason, temporary=True)
        if isinstance(member, staff.StaffRow):
            address = f"session:{member.current_session}"
            if sessions.addressed(address, records or [], membership=membership) is not None:
                return ClaudeRecipient(address)
            if isinstance(target, FixedStaffLookup):
                if isinstance(director_hold, review_hold.DirectorPauseHold):
                    return RecipientLookupFailed(f"no live session answers to staff ID {to}")
                usage_error(f"no live session answers to staff ID {to}")
            return QueuedStaffRecipient(address, member.name, str(member.current_session),
                                        incomplete_name_lookup=isinstance(result, LocalRosterIncomplete)
                                        and not to.startswith(STAFF_PREFIX))
        if to.startswith("session:"):
            return ClaudeRecipient(to)
        reason = f"no staff row or live session for {to!r}"
        print(f"send.py: {reason}", file=sys.stderr)
        raise RecipientNameMissing(reason)

    failed = True
    try:
        route = lookup()
        if native and not isinstance(route, RemoteDelivery):
            owner = _conversation_staff_owner(to[8:], membership)
            checked = _checked_staff_recipient(to, owner)
            if isinstance(checked, RecipientLookupFailed):
                usage_error(checked.reason)
        failed = isinstance(route, RecipientLookupFailed)
        return route
    finally:
        if failed:
            _print_roster_problems(to, problems, observed, membership)


def run(command: list[str], stdin: str, timeout: float, env: dict[str, str] | None = None,
        cwd: Path | None = None) -> tuple[int | None, str, str]:
    """Run command; (exit code or None on timeout, stdout, stderr).

    A timeout stops the process group. Notice deliveries instead inherit their
    supervisor's group, whose whole-job deadline also stops descendants.
    """
    timeout = operation_deadline.remaining(timeout)
    grace = kill_grace()
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          close_fds=True, text=True, env=env, cwd=cwd, start_new_session=os.environ.get("SEND_REPEAT_NOTICE_JOB") != "1") as process:
        try:
            out, err = process.communicate(stdin, timeout=timeout)
            return process.returncode, out, err
        except subprocess.TimeoutExpired:
            try:
                grace = operation_deadline.remaining(grace)
            except TimeoutError:
                grace = 0.0
            for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, None)):
                try:
                    if os.environ.get("SEND_REPEAT_NOTICE_JOB") == "1":
                        process.send_signal(sig)
                    else:
                        process_group.send_process_group(process.pid, sig)
                except ProcessLookupError:
                    pass
                try:
                    out, err = process.communicate(timeout=grace if wait is None and os.environ.get("SEND_REPEAT_NOTICE_JOB") == "1" else wait)
                    return None, out, err
                except subprocess.TimeoutExpired:
                    continue
            return None, "", ""
        finally:
            if command[2:3] == [RELAY_EXEC] and process.returncode is not None:
                remove_dead_identity(process.pid, Path(command[3]))


# The relay guard replaces this text with the approved message, so the model never types the message.
RELAY_MESSAGE_STAND_IN = "approved text"


# Claude Code 2.1.334 measures the SendMessage.summary limit in UTF-16 code units.
SEND_MESSAGE_SUMMARY_LIMIT = 200


def relay_summary(message: Message) -> str:
    """Quote the summary before the cut. Omit a surrogate pair if it crosses the limit."""
    text = quote_sender_lines(message.summary)
    return text.encode("utf-16-le")[:2 * SEND_MESSAGE_SUMMARY_LIMIT].decode("utf-16-le", errors="ignore")


def relay_prompt(message: Message) -> str:
    lines = [
        "You are a relay that delivers one message. Make exactly one SendMessage call:",
        f"- to: {json.dumps(message.to)}",
        f"- summary: {json.dumps(relay_summary(message))}",
        f"- message: {json.dumps(RELAY_MESSAGE_STAND_IN)}",
    ]
    if not message.to.startswith("uds:"):
        lines.append("If that call fails because the name matched no session or more than one, call ListAgents once, "
                     + f"then make the call once more with `to` set to the row whose name is exactly "
                     + f"{json.dumps(message.to)}, followed by its [ref]. If no row has that name, stop.")
    lines.append("Then stop: reply with one line, the SendMessage result. Call no other tool.")
    return "\n".join(lines)


def one_line(text: str, limit: int = 300) -> str:
    return " ".join(text.split())[:limit]


def last_line_text(text: str, limit: int = 300) -> str:
    """Give one line that keeps the end of the text."""
    return " ".join(text.split())[-limit:]


def result_text(content: object) -> str:
    if isinstance(content, str):
        return content
    return " ".join(as_str(as_dict(part).get("text")) for part in as_list(content))


def describe(answer: str) -> str:
    """A SendMessage result as one line: its message and msg_id when it is JSON."""
    fields = as_dict(loads(answer))
    said = as_str(fields.get("message")) or answer
    msg_id = as_str(fields.get("msg_id"))
    return one_line(f"{said} (msg_id {msg_id})" if msg_id else said)


@dataclass(frozen=True)
class CheckedRelayAcceptance:
    """The approved SendMessage call completed on the checked connection."""

    tool_use_id: str
    detail: str


@dataclass(frozen=True)
class RelayRequestNotForwarded:
    """The proxy sent no request bytes to the recipient."""


@dataclass(frozen=True)
class RelayPrefixOnly:
    """The relay started the prefix but did not start the final write."""


@dataclass(frozen=True)
class RelayRequestInterrupted:
    """The proxy may have sent part or all of the request."""

    reason: str


@dataclass(frozen=True)
class RelayRequestForwarded:
    """The proxy completed the approved request write."""

    tool_use_id: str
    payload: str


class RefusedRelayRequest(RecipientNotReached):
    """The relay refused the request before it wrote any bytes."""


class CheckedRelayRejection(RecipientNotReached):
    """The checked recipient rejected the request."""


RelayWriteState = RelayRequestNotForwarded | RelayPrefixOnly | RelayRequestInterrupted | RelayRequestForwarded
RelayForward = RelayWriteState | RefusedRelayRequest


@dataclass
class RelayRecipientWrite:
    """Track the recipient write across the proxy thread and its caller."""

    state: RelayWriteState = field(default_factory=RelayRequestNotForwarded)

    def finish_frame(self, peer: socket.socket, data: bytearray) -> None:
        if review := _review_copy.get(None):
            review.reserve()
        self.state = RelayRequestInterrupted("the proxy did not complete the request")
        peer.sendall(data)

    def send_request_bytes(self, peer: socket.socket, data: bytearray) -> None:
        remaining = memoryview(data)
        timeout = peer.gettimeout()
        deadline = time.monotonic() + timeout if timeout else math.inf
        try:
            while remaining:
                sent = peer.send(remaining)
                if not sent:
                    raise BrokenPipeError("the recipient socket closed during the request write")
                self.state = RelayRequestInterrupted("the proxy did not complete the request")
                remaining = remaining[sent:]
                if remaining and timeout:
                    seconds_left = deadline - time.monotonic()
                    if seconds_left <= 0:
                        raise TimeoutError("timed out")
                    peer.settimeout(seconds_left)
        finally:
            peer.settimeout(timeout)


def _log_relay_mismatch(target: object, sent: object, *, summary_changed: bool) -> None:
    approved = RELAY_MESSAGE_STAND_IN
    target_limit = 256
    record = RelayMismatch(time=now().isoformat(), to=target[:target_limit] if isinstance(target, str) else None,
                           to_truncated=len(as_str(target)) > target_limit)
    if summary_changed:
        record["summary_changed"] = True
    if sent != approved:
        sent_text = as_str(sent)
        first = next((index for index, (before, after) in enumerate(zip(approved, sent_text)) if before != after),
                     min(len(approved), len(sent_text)))
        window = slice(max(0, first - 32), first + 32)
        record["text_difference"] = RelayTextDifference(first_difference=first, approved_window=approved[window],
                                                        sent_window=sent_text[window] if isinstance(sent, str) else None)
    try:
        append_record(STATE / "relay_mismatches.jsonl", record)
    except OSError as error:
        print(f"message relay mismatch log: {error}", file=sys.stderr)


def read_relay(observed: RelayTransportResponse, text: str, *, summary: str | None = None,
               review_delivery: bool = False, staff_delivery: bool = False,
               review_batch: bool = False) -> CheckedRelayAcceptance | Result:
    """Check the proxy write and the result for the approved tool ID."""
    events = [as_dict(loads(line)) for line in observed.stdout.splitlines()]
    sends = [part for event in events if event.get("type") == "assistant"
             for value in as_list(as_dict(event.get("message")).get("content"))
             if (part := as_dict(value)).get("type") == "tool_use" and part.get("name") == "SendMessage"]
    for call in sends:
        inputs = as_dict(call.get("input"))
        target, sent = inputs.get("to"), inputs.get("message")
        summary_changed = summary is not None and inputs.get("summary") != summary
        if target != observed.target or sent != RELAY_MESSAGE_STAND_IN or summary_changed:
            _log_relay_mismatch(target, sent, summary_changed=summary_changed)
    forward = observed.forward
    if isinstance(forward, RefusedRelayRequest):
        return forward
    if isinstance(forward, RelayRequestInterrupted):
        return _unaccepted_relay(forward, forward.reason)
    mode = next((as_str(event.get("permissionMode")) for event in events
                 if event.get("type") == "system" and event.get("subtype") == "init"), "unknown")
    if not sends:
        reason = "the relay made no SendMessage call"
        if observed.tool_output is RelayToolOutput.INCLUDE:
            said = next((as_str(event.get("result")) for event in reversed(events) if event.get("type") == "result"), "")
            reason += f": {one_line(said) or 'no output'}"
        return _unaccepted_relay(forward, reason, queue_if_unsent=True)
    if len(sends) == 1:
        call = sends[0]
    else:
        forwarded_calls = [call for call in sends if isinstance(forward, RelayRequestForwarded)
                           and call.get("id") == forward.tool_use_id]
        if len(forwarded_calls) != 1:
            return _unaccepted_relay(forward, f"{len(sends)} SendMessage calls")
        call = forwarded_calls[0]
    inputs = as_dict(call.get("input"))
    changed = (inputs.get("to") != observed.target or inputs.get("message") != RELAY_MESSAGE_STAND_IN
               or (summary is not None and inputs.get("summary") != summary))
    tool_id = as_str(call.get("id"))
    approved_forward = forward == RelayRequestForwarded(tool_id, text)
    if changed and not approved_forward:
        reason = "SendMessage used a different target or payload"
        if isinstance(forward, RelayRequestNotForwarded):
            return RefusedRelayRequest("refused", reason)
        return _unaccepted_relay(forward, reason)
    results = [part for event in events if event.get("type") == "user"
               for value in as_list(as_dict(event.get("message")).get("content"))
               if (part := as_dict(value)).get("type") == "tool_result" and part.get("tool_use_id") == tool_id]
    if not tool_id or len(results) != 1:
        return _unaccepted_relay(forward, "SendMessage did not return one matching result")
    result = results[0]
    answer = result_text(result.get("content"))
    success = as_dict(loads(answer)).get("success")
    tool_detail = describe(answer) if observed.tool_output is RelayToolOutput.INCLUDE else ""
    if result.get("is_error") is True or success is False:
        detail = tool_detail or "SendMessage rejected the message"
        reason = as_str(as_dict(loads(answer)).get("message")) or answer
        if reason.startswith("Failed to send to uds:"):
            reason = reason.partition(": ")[2]
        if _transient_socket_error(reason):
            return _relay_transport_failure(forward, detail)
        if isinstance(forward, RelayRequestNotForwarded):
            if reason.startswith("No agent named "):
                return RecipientNotReached("queued", detail)
            return RefusedRelayRequest("refused", detail)
        if approved_forward:
            if staff_delivery or _review_copy.get(None) is not None:
                return CheckedRelayRejection("failed", detail)
            return Result("failed" if review_delivery or review_batch else "refused", detail)
        return _unaccepted_relay(forward, detail)
    if success is not True:
        return _unaccepted_relay(forward, tool_detail or "SendMessage did not confirm success")
    if not approved_forward:
        return _unaccepted_relay(forward, "SendMessage has no matching completed proxy forward")
    detail = f"mode {mode}; verbatim; {tool_detail}"
    if changed:
        detail += "; guard set the approved input"
    if len(sends) > 1:
        detail += f"; forwarded 1 of {len(sends)} SendMessage calls"
    return CheckedRelayAcceptance(tool_id, detail)


def _transient_socket_error(reason: str) -> bool:
    """Read the socket error when a transport returns only its text."""
    reason = reason.removeprefix("cannot check the messaging socket: ").removeprefix("Error: ").strip()
    if reason in ("the snapshot names a different Claude messaging socket", "the owner has no messaging socket"):
        return True
    if reason.lower().startswith(("timed out", "connection reset by peer", "broken pipe", "socket is busy")):
        return True
    code = reason.removeprefix("connect ").removeprefix("write ").removeprefix("read ").partition(" ")[0].rstrip(":")
    return any(reason.startswith(f"[Errno {number}]") or code == errno.errorcode[number] for number in (
        errno.EAGAIN, errno.EBUSY, errno.ENOENT, errno.ECONNREFUSED, errno.ECONNRESET, errno.EPIPE, errno.ETIMEDOUT,
        errno.EMFILE, errno.EINTR, errno.EACCES))


def _relay_transport_failure(forward: RelayForward, reason: str) -> Result:
    if isinstance(forward, RelayRequestNotForwarded):
        return RelayNotStarted("failed", reason)
    if isinstance(forward, RelayPrefixOnly):
        return RelayTransportFailure("failed", reason)
    return _unaccepted_relay(forward, reason)


def _unaccepted_relay(forward: RelayForward, reason: str, *, queue_if_unsent: bool = False) -> Result:
    if isinstance(forward, RefusedRelayRequest):
        return forward
    if isinstance(forward, RelayPrefixOnly):
        return Result("failed", reason)
    if isinstance(forward, RelayRequestNotForwarded):
        return RecipientNotReached("queued" if queue_if_unsent else "failed", reason)
    return UncertainRelayDelivery("failed", f"{reason}; delivery unconfirmed")


def claude_binary() -> str | None:
    path = os.pathsep.join((str(Path.home() / ".local/bin"), os.environ.get("PATH", os.defpath)))
    try:
        return agent_program.resolve_program("claude", environment={**os.environ, "PATH": path})
    except FileNotFoundError:
        return None


@dataclass(frozen=True)
class SocketAttemptValidated:
    """The fixed recipient still owns the socket."""


class RelayToolOutput(Enum):
    INCLUDE = "include tool output in the result"
    OMIT = "omit tool output from the result"


@dataclass(frozen=True)
class RelayTransportResponse:
    code: int | None
    stdout: str
    stderr: str
    target: str
    forward: RelayForward
    tool_output: RelayToolOutput = RelayToolOutput.INCLUDE


RELAY_TOOL_GUARD = """
import json
from pathlib import Path
import sys

try:
    required = json.loads(Path(sys.argv[1]).read_text())
    event = json.load(sys.stdin)
    inputs = event["tool_input"]
    tool_id = event["tool_use_id"]
    if event["tool_name"] != "SendMessage" or not isinstance(tool_id, str) or not tool_id:
        raise ValueError("unexpected SendMessage input")
    output = json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "allow",
        "updatedInput": {**inputs, **required},
    }})
    with Path(sys.argv[2]).open("x") as approval:
        approval.write(tool_id)
    print(output)
except Exception:
    sys.exit(2)
"""


def _relay_settings(directory: Path, message: Message, payload: str, approved: Path) -> str:
    expected = directory / "expected.json"
    write_atomic(expected, json.dumps({"to": message.to, "message": payload,
                                       "summary": relay_summary(message)}))
    guard = shlex.join([sys.executable, "-I", "-S", "-c", RELAY_TOOL_GUARD, str(expected), str(approved)])
    return json.dumps({
        "env": {"CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS": "1"},
        "hooks": {"PreToolUse": [{"matcher": "SendMessage",
                                "hooks": [{"type": "command", "command": guard, "onFailure": "block"}]}]},
    })


CLAUDE_RELAY_ENVELOPE = re.compile(
    r'<cross-session-message'
    + "".join(rf'(?: {field}="[^"<>\r\n]+")?' for field in
              ("from", "from-session", "hop-chain", "from-name", "from-mode", "from-plugin"))
    + r'>\n(.*)\n</cross-session-message>', re.DOTALL)
# Claude caps the request at 1 Mi UTF-16 code units. Each unit uses at most three UTF-8 bytes.
CLAUDE_RELAY_MAX_BYTES = 3 * 1048576


# The two tag passes use the bracket sets from Claude Code 2.1.319.
_CLAUDE_RELAY_OPENERS = "<˂ᐸᚲ‹≮≺⊀⋖〈❬❮❰⟨⦑⦓⧼⩹⪦〈︿﹤＜𝈶≪⋘⪡⫷⟪︽"
_CLAUDE_RELAY_CLOSERS = ">˃ᐳ›≯≻⊁⋗〉❭❯❱⟩⧽〉﹀﹥＞𖼿𝈷"
_CLAUDE_RELAY_SLASHES = "/／∕⁄"
_CLAUDE_RELAY_NAME_CHARS = r"A-Za-z0-9_\-ſK"
_CLAUDE_RELAY_TAG_NAMES = ("cross-session-message", "teammate-message", "agent-message")
_CLAUDE_RELAY_TAG_GAP = (
      r"\u00ad\u034f\u0600-\u0605\u061c\u06dd\u070f\u0890\u0891\u08e2\u115f\u1160\u17b4\u17b5"
    + r"\u180b-\u180f\u200b-\u200f\u202a-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff0-"
    + r"\ufffb\U000110bd\U000110cd\U00013430-\U0001343f\U0001bca0-\U0001bca3\U0001d173-\U0001d17a"
    + r"\U00016fe4\U000e0000-\U000e0fff\u0300-\u0344\u0346-\u036f\u0483-\u0489\u0591-\u05bd\u05bf"
    + r"\u05c1\u05c2\u05c4\u05c5\u05c7\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06dc\u06df-\u06e4"
    + r"\u06e7\u06e8\u06ea-\u06ed\u1ab0-\u1aff\u1dc0-\u1dff\u20d0-\u20ff\u3099\u309a\ufe20-\ufe2f"
    + r"\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029"
)
_CLAUDE_RELAY_SEPARATORS = r"\-_ˍ˗֊־ـߺ᐀᠆‐‑‒–—―‗‿⁀⁃⁔⁻₋−➖⸗⸚⸺⸻⹀⹝〜〰゠ー︱︲︳︴﹍﹎﹏﹘﹣－＿ｰ𐵮𐺭"


# These Unicode folds only affect the text Claude reads to find a tag.
# The keys give the letters in each fold or a special character in that reading.
_CLAUDE_RELAY_FOLDS = {
    "-": "˗֊־᠆‐‑‒–—―⁃⁻₋−➖⸗⸚⸺⸻⹝〜〰ー︱︲﹘﹣－ｰ\U00010d6e𐺭",
    "0": "⁰₀⓪０\U0001ccf0𝟎𝟘𝟢𝟬𝟶🯰",
    "1": "¹₁①１\U0001ccf1𝟏𝟙𝟣𝟭𝟷🯱",
    "10": "⑩",
    "11": "⑪",
    "12": "⑫",
    "13": "⑬",
    "14": "⑭",
    "15": "⑮",
    "16": "⑯",
    "17": "⑰",
    "18": "⑱",
    "19": "⑲",
    "2": "²₂②２\U0001ccf2𝟐𝟚𝟤𝟮𝟸🯲",
    "20": "⑳",
    "21": "㉑",
    "22": "㉒",
    "23": "㉓",
    "24": "㉔",
    "25": "㉕",
    "26": "㉖",
    "27": "㉗",
    "28": "㉘",
    "29": "㉙",
    "3": "³₃③３\U0001ccf3𝟑𝟛𝟥𝟯𝟹🯳",
    "30": "㉚",
    "31": "㉛",
    "32": "㉜",
    "33": "㉝",
    "34": "㉞",
    "35": "㉟",
    "36": "㊱",
    "37": "㊲",
    "38": "㊳",
    "39": "㊴",
    "4": "⁴₄④４\U0001ccf4𝟒𝟜𝟦𝟰𝟺🯴",
    "40": "㊵",
    "41": "㊶",
    "42": "㊷",
    "43": "㊸",
    "44": "㊹",
    "45": "㊺",
    "46": "㊻",
    "47": "㊼",
    "48": "㊽",
    "49": "㊾",
    "5": "⁵₅⑤５\U0001ccf5𝟓𝟝𝟧𝟱𝟻🯵",
    "50": "㊿",
    "6": "⁶₆⑥６\U0001ccf6𝟔𝟞𝟨𝟲𝟼🯶",
    "7": "⁷₇⑦７\U0001ccf7𝟕𝟟𝟩𝟳𝟽🯷",
    "8": "⁸₈⑧８\U0001ccf8𝟖𝟠𝟪𝟴𝟾🯸",
    "9": "⁹₉⑨９\U0001ccf9𝟗𝟡𝟫𝟵𝟿🯹",
    "_": "\u02cdـߺ‗‿⁀⁔︳︴﹍﹎﹏＿",
    "a": (
          "ªÀÁÂÃÄÅàáâãäåĀāĂăĄąǍǎǞǟǠǡǺǻȀȁȂȃȦȧɑΆΑάαАаӐӑӒӓᎪᴀᴬᵃᵅḀḁẠạẢảẤấẦầẨẩẪẫẬậẮắẰằẲẳẴẵẶặἀἁἂἃἄἅἆἇἈἉἊἋἌἍἎ"
        + "ἏὰάᾀᾁᾂᾃᾄᾅᾆᾇᾈᾉᾊᾋᾌᾍᾎᾏᾰᾱᾲᾳᾴᾶᾷᾸᾹᾺΆᾼₐÅⒶⓐⱭⲀⲁꓮꭺＡａ\U0001ccd6𝐀𝐚𝐴𝑎𝑨𝒂𝒜𝒶𝓐𝓪𝔄𝔞𝔸𝕒𝕬𝖆𝖠𝖺𝗔𝗮𝘈𝘢𝘼𝙖𝙰𝚊𝚨𝛂𝛢𝛼𝜜𝜶𝝖𝝰𝞐𝞪𞀰𞁑"
        + "🄰"
    ),
    "au": "㍳",
    "b": "ʙΒβϐВвᏏᏴᏼᲀᴮᵇḂḃḄḅḆḇℬⒷⓑⲂⲃꓐꮟＢｂ𐞄\U0001ccd7𝐁𝐛𝐵𝑏𝑩𝒃\U0001d49d𝒷𝓑𝓫𝔅𝔟𝔹𝕓𝕭𝖇𝖡𝖻𝗕𝗯𝘉𝘣𝘽𝙗𝙱𝚋𝚩𝛣𝜝𝝗𝞑🄱",
    "bar": "㍴",
    "bq": "㏃",
    "c": (
          "ÇçĆćĈĉĊċČčϲϹСсᏟᲃᴄᶜḈḉℂℭⅭⅽⒸⓒⲤⲥꓚꟲꮯＣｃ\U0001ccd8𝐂𝐜𝐶𝑐𝑪𝒄𝒞𝒸𝓒𝓬\U0001d506𝔠\U0001d53a𝕔𝕮𝖈𝖢𝖼𝗖𝗰𝘊𝘤𝘾𝙘𝙲𝚌𞀿𞁞🄫"
        + "🄲"
    ),
    "cal": "㎈",
    "cc": "㏄",
    "cd": "㏅🄭",
    "cm": "㎝",
    "cm2": "㎠",
    "cm3": "㎤",
    "d": "ĎďԀԁᎠᏧᴅᴰᵈḊḋḌḍḎḏḐḑḒḓⅅⅆⅮⅾⒹⓓꓓꭰꮷＤｄ\U0001ccd9𝐃𝐝𝐷𝑑𝑫𝒅𝒟𝒹𝓓𝓭𝔇𝔡𝔻𝕕𝕯𝖉𝖣𝖽𝗗𝗱𝘋𝘥𝘿𝙙𝙳𝚍🄳",
    "da": "㍲",
    "db": "㏈",
    "dj": "🆐",
    "dl": "㎗",
    "dm": "㍷",
    "dm2": "㍸",
    "dm3": "㍹",
    "dz": "ǄǅǆǱǲǳ",
    "e": (
          "ÈÉÊËèéêëĒēĔĕĖėĘęĚěȄȅȆȇȨȩΈΕέεϵЀЁЕеѐёӖӗᎬᴇᴱᵉḔḕḖḗḘḙḚḛḜḝẸẹẺẻẼẽẾếỀềỂểỄễỆệἐἑἒἓἔἕἘἙἚἛἜἝὲέῈΈₑℯℰⅇⒺⓔⲈ"
        + "ⲉꓰꭼＥｅ\U0001ccda𝐄𝐞𝐸𝑒𝑬𝒆\U0001d4a0\U0001d4ba𝓔𝓮𝔈𝔢𝔼𝕖𝕰𝖊𝖤𝖾𝗘𝗲𝘌𝘦𝙀𝙚𝙴𝚎𝚬𝛆𝛜𝛦𝜀𝜖𝜠𝜺𝝐𝝚𝝴𝞊𝞔𝞮𝟄𞀵𞁖🄴"
    ),
    "erg": "㋍",
    "ev": "㋎",
    "f": "ᶠḞḟℱⒻⓕꓝꜰꟳＦｆ\U0001ccdb𝐅𝐟𝐹𝑓𝑭𝒇\U0001d4a1𝒻𝓕𝓯𝔉𝔣𝔽𝕗𝕱𝖋𝖥𝖿𝗙𝗳𝘍𝘧𝙁𝙛𝙵𝚏🄵",
    "fax": "℻",
    "ff": "ﬀ",
    "ffi": "ﬃ",
    "ffl": "ﬄ",
    "fi": "ﬁ",
    "fl": "ﬂ",
    "fm": "㎙",
    "g": "ĜĝĞğĠġĢģǦǧǴǵɡɢՑցᏀᴳᵍᶢḠḡℊⒼⓖꓖꞬꮐＧｇ𐞒\U0001ccdc𝐆𝐠𝐺𝑔𝑮𝒈𝒢\U0001d4bc𝓖𝓰𝔊𝔤𝔾𝕘𝕲𝖌𝖦𝗀𝗚𝗴𝘎𝘨𝙂𝙜𝙶𝚐🄶",
    "gal": "㏿",
    "gb": "㎇",
    "ghz": "㎓",
    "gpa": "㎬",
    "gy": "㏉",
    "h": (
          "ĤĥȞȟʜʰΉΗηНнҺһՀհᎻᏂᴴḢḣḤḥḦḧḨḩḪḫẖἨἩἪἫἬἭἮἯᾘᾙᾚᾛᾜᾝᾞᾟῊΉῌₕℋℌℍℎⒽⓗⲎⲏꓧꮋꮒＨｈ𐞖\U0001ccdd𝐇𝐡𝐻\U0001d455𝑯𝒉"
        + "\U0001d4a3𝒽𝓗𝓱\U0001d50b𝔥\U0001d53f𝕙𝕳𝖍𝖧𝗁𝗛𝗵𝘏𝘩𝙃𝙝𝙷𝚑𝚮𝛨𝜢𝝜𝞖🄷"
    ),
    "ha": "㏊",
    "hg": "㋌",
    "hp": "㏋",
    "hpa": "㍱",
    "hv": "🅊",
    "hz": "㎐",
    "i": (
          "ÌÍÎÏìíîïĨĩĪīĬĭĮįİıƖǏǐȈȉȊȋɩɪͅΊΐΙΪίιϊІЇіїᴵᵢᶥᶦḬḭḮḯỈỉỊịἰἱἲἳἴἵἶἷἸἹἺἻἼἽἾἿὶίιῐῑῒΐῖῗῘῙῚΊⁱℐℑℹⅈⅠⅰⒾⓘⲒ"
        + "ⲓꓲꞮＩｉ\U0001ccde𝐈𝐢𝐼𝑖𝑰𝒊\U0001d4a4𝒾𝓘𝓲\U0001d50c𝔦𝕀𝕚𝕴𝖎𝖨𝗂𝗜𝗶𝘐𝘪𝙄𝙞𝙸𝚒𝚤𝚰𝛊𝛪𝜄𝜤𝜾𝝞𝝸𝞘𝞲𞁌𞁨🄸"
    ),
    "ii": "Ⅱⅱ",
    "iii": "Ⅲⅲ",
    "ij": "Ĳĳ",
    "in": "㏌",
    "iu": "㍺",
    "iv": "Ⅳⅳ",
    "ix": "Ⅸⅸ",
    "j": "ĴĵǰʲͿϳЈјᎫᴊᴶⅉⒿⓙⱼꓙꭻＪｊ\U0001ccdf𝐉𝐣𝐽𝑗𝑱𝒋𝒥𝒿𝓙𝓳𝔍𝔧𝕁𝕛𝕵𝖏𝖩𝗃𝗝𝗷𝘑𝘫𝙅𝙟𝙹𝚓𞁍🄹",
    "k": "ĶķǨǩΚκϰЌКкќᏦᴋᴷᵏḰḱḲḳḴḵₖKⓀⓚⲔⲕꓗꮶＫｋ\U0001cce0𝐊𝐤𝐾𝑘𝑲𝒌𝒦𝓀𝓚𝓴𝔎𝔨𝕂𝕜𝕶𝖐𝖪𝗄𝗞𝗸𝘒𝘬𝙆𝙠𝙺𝚔𝚱𝛋𝛞𝛫𝜅𝜘𝜥𝜿𝝒𝝟𝝹𝞌𝞙𝞳𝟆𞀹𞁚🄺",
    "ka": "㎄",
    "kb": "㎅",
    "kcal": "㎉",
    "kg": "㎏",
    "khz": "㎑",
    "kk": "㏍",
    "kl": "㎘",
    "km": "㎞㏎",
    "km2": "㎢",
    "km3": "㎦",
    "kpa": "㎪",
    "kt": "㏏",
    "kv": "㎸",
    "kw": "㎾",
    "l": "ĹĺĻļĽľʟˡӀӏᏞᴸᶫḶḷḸḹḺḻḼḽₗℒℓⅬⅼⓁⓛꓡꮮＬｌ\U0001cce1𝐋𝐥𝐿𝑙𝑳𝒍\U0001d4a7𝓁𝓛𝓵𝔏𝔩𝕃𝕝𝕷𝖑𝖫𝗅𝗟𝗹𝘓𝘭𝙇𝙡𝙻𝚕𞁐🄻",
    "lj": "Ǉǈǉ",
    "lm": "㏐",
    "ln": "㏑",
    "log": "㏒",
    "ltd": "㋏",
    "lx": "㏓",
    "m": "µΜμМмᎷᴍᴹᵐḾḿṀṁṂṃₘℳⅯⅿⓂⓜⲘⲙꓟꮇＭｍ\U0001cce2𝐌𝐦𝑀𝑚𝑴𝒎\U0001d4a8𝓂𝓜𝓶𝔐𝔪𝕄𝕞𝕸𝖒𝖬𝗆𝗠𝗺𝘔𝘮𝙈𝙢𝙼𝚖𝚳𝛭𝜧𝝡𝞛𞀻🄼",
    "m2": "㎡",
    "m3": "㎥",
    "ma": "㎃",
    "mb": "㎆㏔",
    "mc": "🅪",
    "md": "🅫",
    "mg": "㎎",
    "mhz": "㎒",
    "mil": "㏕",
    "ml": "㎖",
    "mm": "㎜",
    "mm2": "㎟",
    "mm3": "㎣",
    "mol": "㏖",
    "mpa": "㎫",
    "mr": "🅬",
    "ms": "㎳",
    "mv": "㎷㎹🅋",
    "mw": "㎽㎿",
    "n": "ÑñŃńŅņŇňǸǹɴՈոᴺᶰṄṅṆṇṈṉṊṋⁿₙℕⓃⓝⲚⲛꓠＮｎ\U0001cce3𝐍𝐧𝑁𝑛𝑵𝒏𝒩𝓃𝓝𝓷𝔑𝔫\U0001d545𝕟𝕹𝖓𝖭𝗇𝗡𝗻𝘕𝘯𝙉𝙣𝙽𝚗𝚴𝛮𝜨𝝢𝞜🄽",
    "na": "㎁",
    "nf": "㎋",
    "nj": "Ǌǋǌ",
    "nm": "㎚",
    "no": "№",
    "ns": "㎱",
    "nv": "㎵",
    "nw": "㎻",
    "o": (
          "ºÒÓÔÕÖòóôõöŌōŎŏŐőƠơǑǒǪǫǬǭȌȍȎȏȪȫȬȭȮȯȰȱΌΟοόОоӦӧՕօᲂᴏᴼᵒṌṍṎṏṐṑṒṓỌọỎỏỐốỒồỔổỖỗỘộỚớỜờỞởỠỡỢợὀὁὂὃὄὅὈ"
        + "ὉὊὋὌὍὸόῸΌₒℴⓄⓞⲞⲟꓳＯｏ\U0001cce4𝐎𝐨𝑂𝑜𝑶𝒐𝒪\U0001d4c4𝓞𝓸𝔒𝔬𝕆𝕠𝕺𝖔𝖮𝗈𝗢𝗼𝘖𝘰𝙊𝙤𝙾𝚘𝚶𝛐𝛰𝜊𝜪𝝄𝝤𝝾𝞞𝞸𞀼𞁜🄾"
    ),
    "ov": "㍵",
    "p": "ΡρϱРрᏢᴘᴾᵖᵨṔṕṖṗῤῥῬₚℙⓅⓟⲢⲣꓑꮲＰｐ\U0001cce5𝐏𝐩𝑃𝑝𝑷𝒑𝒫𝓅𝓟𝓹𝔓𝔭\U0001d547𝕡𝕻𝖕𝖯𝗉𝗣𝗽𝘗𝘱𝙋𝙥𝙿𝚙𝚸𝛒𝛠𝛲𝜌𝜚𝜬𝝆𝝔𝝦𝞀𝞎𝞠𝞺𝟈𞀾🄿",
    "pa": "㎀㎩",
    "pc": "㍶",
    "pf": "㎊",
    "ph": "㏗",
    "ppm": "㏙",
    "ppv": "🅎",
    "pr": "㏚",
    "ps": "㎰",
    "pte": "㉐",
    "pv": "㎴",
    "pw": "㎺",
    "q": "ԚԛԶզℚⓆⓠꟴＱｑ𐞥\U0001cce6𝐐𝐪𝑄𝑞𝑸𝒒𝒬𝓆𝓠𝓺𝔔𝔮\U0001d548𝕢𝕼𝖖𝖰𝗊𝗤𝗾𝘘𝘲𝙌𝙦𝚀𝚚🅀",
    "r": (
          "ŔŕŖŗŘřƦȐȑȒȓʀʳᎡᏒᴿᵣṘṙṚṛṜṝṞṟℛℜℝⓇⓡꓣꭱꮢＲｒ𐞪\U0001cce7𝐑𝐫𝑅𝑟𝑹𝒓\U0001d4ad𝓇𝓡𝓻\U0001d515𝔯\U0001d549𝕣𝕽𝖗𝖱"
        + "𝗋𝗥𝗿𝘙𝘳𝙍𝙧𝚁𝚛🄬🅁"
    ),
    "rad": "㎭",
    "rs": "₨",
    "s": "ŚśŜŝŞşŠšſȘșˢЅѕᏚṠṡṢṣṤṥṦṧṨṩẛₛⓈⓢꓢꜱ\ua7f1ꮪＳｓ\U0001cce8𝐒𝐬𝑆𝑠𝑺𝒔𝒮𝓈𝓢𝓼𝔖𝔰𝕊𝕤𝕾𝖘𝖲𝗌𝗦𝘀𝘚𝘴𝙎𝙨𝚂𝚜𞁩🅂",
    "sd": "🅌",
    "sm": "℠",
    "sr": "㏛",
    "ss": "ßẞ🅍",
    "st": "ﬅﬆ",
    "sv": "㏜",
    "t": "ŢţŤťȚțΤτТтᎢᲄᲅᴛᵀᵗṪṫṬṭṮṯṰṱẗₜⓉⓣⲦⲧꓔꭲＴｔ\U0001cce9𝐓𝐭𝑇𝑡𝑻𝒕𝒯𝓉𝓣𝓽𝔗𝔱𝕋𝕥𝕿𝖙𝖳𝗍𝗧𝘁𝘛𝘵𝙏𝙩𝚃𝚝𝚻𝛕𝛵𝜏𝜯𝝉𝝩𝞃𝞣𝞽𞁀🅃",
    "tel": "℡",
    "thz": "㎔",
    "tm": "™",
    "u": (
          "ÙÚÛÜùúûüŨũŪūŬŭŮůŰűŲųƯưǓǔǕǖǗǘǙǚǛǜȔȕȖȗΰϋύՍսᏌᴜᵁᵘᵤᶸṲṳṴṵṶṷṸṹṺṻỤụỦủỨứỪừỬửỮữỰựὐὑὒὓὔὕὖὗὺύῠῡῢΰῦῧⓊⓤꓴ"
        + "ꮜＵｕ\U0001ccea𝐔𝐮𝑈𝑢𝑼𝒖𝒰𝓊𝓤𝓾𝔘𝔲𝕌𝕦𝖀𝖚𝖴𝗎𝗨𝘂𝘜𝘶𝙐𝙪𝚄𝚞𝛖𝜐𝝊𝞄𝞾🅄"
    ),
    "v": "ѴѵѶѷᏙᴠᵛᵥṼṽṾṿⅤⅴⓋⓥⱽꓦꮩＶｖ\U0001cceb𝐕𝐯𝑉𝑣𝑽𝒗𝒱𝓋𝓥𝓿𝔙𝔳𝕍𝕧𝖁𝖛𝖵𝗏𝗩𝘃𝘝𝘷𝙑𝙫𝚅𝚟𝛎𝜈𝝂𝝼𝞶🅅",
    "vi": "Ⅵⅵ",
    "vii": "Ⅶⅶ",
    "viii": "Ⅷⅷ",
    "w": "ŴŵʷԜԝᎳᏔᴡᵂẀẁẂẃẄẅẆẇẈẉẘ\u209dⓌⓦꓪꮃꮤＷｗ\U0001ccec𝐖𝐰𝑊𝑤𝑾𝒘𝒲𝓌𝓦𝔀𝔚𝔴𝕎𝕨𝖂𝖜𝖶𝗐𝗪𝘄𝘞𝘸𝙒𝙬𝚆𝚠🅆",
    "wb": "㏝",
    "wc": "🅏",
    "wz": "🄮",
    "x": "ˣΧχХхᵡᵪẊẋẌẍₓⅩⅹⓍⓧⲬⲭꓫＸｘ\U0001cced𝐗𝐱𝑋𝑥𝑿𝒙𝒳𝓍𝓧𝔁𝔛𝔵𝕏𝕩𝖃𝖝𝖷𝗑𝗫𝘅𝘟𝘹𝙓𝙭𝚇𝚡𝚾𝛘𝛸𝜒𝜲𝝌𝝬𝞆𝞦𝟀𞁃𞁡🅇",
    "xi": "Ⅺⅺ",
    "xii": "Ⅻⅻ",
    "y": (
          "ÝýÿŶŷŸȲȳʏʸΎΫϒϓϔЎУуўӮӯӰӱӲӳᎩẎẏẙỲỳỴỵỶỷỸỹὙὛὝὟῨῩῪΎ\u209eⓎⓨⲨⲩꓬꭹＹｙ𐞲\U0001ccee𝐘𝐲𝑌𝑦𝒀𝒚𝒴𝓎𝓨𝔂𝔜𝔶𝕐𝕪𝖄𝖞𝖸𝗒𝗬𝘆"
        + "𝘠𝘺𝙔𝙮𝚈𝚢𝚼𝛶𝜰𝝪𝞤𞁁𞁟🅈"
    ),
    "z": (
          "ŹźŻżŽžΖζᏃᴢᶻẐẑẒẓẔẕ\u209fℤℨⓏⓩⲌⲍꓜꮓＺｚ\U0001ccef𝐙𝐳𝑍𝑧𝒁𝒛𝒵𝓏𝓩𝔃\U0001d51d𝔷\U0001d551𝕫𝖅𝖟𝖹𝗓𝗭𝘇𝘡𝘻𝙕𝙯𝚉𝚣𝚭𝛧𝜡"
        + "𝝛𝞕🅉"
    ),
    "\ue100": "Νν",
    "\ue101": "Υυ",
    "\ue1f0": "᐀⹀゠",
}
_CLAUDE_RELAY_READING = {
    ord(ch): chr(0xe000 + ord(fold[0])) + "".join(chr(0xe200 + ord(tail)) for tail in fold[1:])
    if fold.isascii() else fold
    for fold, glyphs in _CLAUDE_RELAY_FOLDS.items()
    for ch in glyphs
}
# Original private-use characters cannot act as markers in the folded reading.
_CLAUDE_RELAY_READING.update(dict.fromkeys(range(0xe020, 0xe07f), "\ufffd"))
_CLAUDE_RELAY_READING.update(dict.fromkeys(range(0xe100, 0xe200), "\ufffd"))
_CLAUDE_RELAY_READING.update(dict.fromkeys(range(0xe220, 0xe27f), "\ufffd"))


def _claude_relay_tag_pattern(tag: str, *, folded: bool) -> str:
    """Build the tag spelling for one of the two escape passes."""
    letters: list[str] = []
    for char in tag:
        if char == "-":
            choices = r"_\-\ue05f\ue02d\ue25f\ue22d\ue1f0" if folded else _CLAUDE_RELAY_SEPARATORS
        else:
            choices = char + char.upper()
            if char == "s":
                choices += "ſ"
            if folded:
                choices += chr(0xe000 + ord(char)) + chr(0xe200 + ord(char))
                if char in "nv":
                    choices += "\ue100"
                if char in "uy":
                    choices += "\ue101"
        letters.append(f"[{choices}]")
    return f"[{_CLAUDE_RELAY_TAG_GAP}]*+".join(letters)


_CLAUDE_RELAY_OPENER = rf"[{_CLAUDE_RELAY_OPENERS}](?!\\)"
_CLAUDE_RELAY_TAG_BOUNDARY = rf"(?![{_CLAUDE_RELAY_NAME_CHARS}])"
_CLAUDE_RELAY_TAG_FILLER = _CLAUDE_RELAY_NAME_CHARS + _CLAUDE_RELAY_OPENERS + _CLAUDE_RELAY_CLOSERS
_CLAUDE_RELAY_FOLDED_TAGS = "|".join(_claude_relay_tag_pattern(tag, folded=True) for tag in _CLAUDE_RELAY_TAG_NAMES)
_CLAUDE_RELAY_CLOSE_NAME = _claude_relay_tag_pattern(_CLAUDE_RELAY_TAG_NAMES[0], folded=False)


@cache
def _claude_relay_escapes() -> tuple[re.Pattern[str], re.Pattern[str]]:
    """Compile the opening and closing tag escapes on first use; together they cost about 30 ms of CPU."""
    first = re.compile(
        _CLAUDE_RELAY_OPENER
        + rf"(?=[^{_CLAUDE_RELAY_TAG_FILLER}]*?(?:{_CLAUDE_RELAY_FOLDED_TAGS}){_CLAUDE_RELAY_TAG_BOUNDARY})"
    )
    close = re.compile(
        _CLAUDE_RELAY_OPENER
        + rf"(?=[^{_CLAUDE_RELAY_TAG_FILLER}{_CLAUDE_RELAY_SLASHES}]*+[{_CLAUDE_RELAY_SLASHES}]"
        + rf"[^{_CLAUDE_RELAY_TAG_FILLER}]*+{_CLAUDE_RELAY_CLOSE_NAME}{_CLAUDE_RELAY_TAG_BOUNDARY})"
    )
    return first, close


_CLAUDE_RELAY_ANY_OPENER = re.compile(f"[{_CLAUDE_RELAY_OPENERS}]")


def _encode_claude_relay_body(text: str) -> str:
    """Match the message body escape in Claude Code 2.1.319."""
    if _CLAUDE_RELAY_ANY_OPENER.search(text) is None:
        return text
    first_escape, close_escape = _claude_relay_escapes()

    # Find message tags in the folded reading. Replace only the opener in the original text.
    reading = text.translate(_CLAUDE_RELAY_READING)
    expanded = len(reading) != len(text)
    parts: list[str] = []
    start = position = offset = 0
    for match in first_escape.finditer(reading):
        if expanded:
            while offset < match.start():
                char = text[position]
                offset += len(_CLAUDE_RELAY_READING.get(ord(char), char))
                position += 1
        else:
            position = match.start()
        parts.extend((text[start:position], "<\\"))
        start = position + 1
    parts.append(text[start:])

    # The envelope also escapes closing cross-session tags in the original spelling.
    return close_escape.sub(r"<\\", "".join(parts))


def _matched_relay_payload(wire: bytearray, expected: str) -> str | RefusedRelayRequest:
    """Match the Claude message body inside one request and its optional auth row."""
    try:
        rows = wire.decode("utf-8").removesuffix("\n").split("\n", 2)
    except UnicodeError:
        return RefusedRelayRequest("failed", "the relay request is not UTF-8")
    if len(rows) == 2:
        auth = as_dict(loads(rows[0]))
        if auth.get("type") != "auth" or not as_str(auth.get("token")):
            return RefusedRelayRequest("failed", "the relay request has an invalid auth row")
    elif len(rows) != 1:
        return RefusedRelayRequest("failed", "the relay sent more than one request")
    request = as_dict(loads(rows[-1]))
    message = as_dict(request.get("message"))
    if (request.get("type") != "user" or request.get("priority") != "next" or "file_attachments" in request
            or message.get("role") != "user"):
        return RefusedRelayRequest("failed", "the relay request has an invalid user frame")
    envelope = CLAUDE_RELAY_ENVELOPE.fullmatch(as_str(message.get("content")))
    if envelope is None or envelope[1] != _encode_claude_relay_body(expected):
        return RefusedRelayRequest("failed", "the relay request does not match the approved payload")
    return expected


@dataclass
class ReviewCopy:
    """The socket write and the receipt for one review attempt."""
    key: str
    person: str
    mailbox: str
    proof: RelayTranscriptReceipt
    notice: str = ""
    count: int = 0

    def reserve(self) -> None:
        with key_states(require_readable=True) as states:
            state = states.setdefault(self.key, {"last": {}})
            if not self.notice:
                self.notice = state.setdefault("review_notices", {}).setdefault(self.person, uuid.uuid4().hex)
            attempt = states.setdefault("kept-attempt:" + self.notice, {"last": {}})
            counts = attempt.setdefault("delivery_copies", {})
            count = max(counts.get(self.mailbox, 0), len(attempt.get("kept_receipts", []))) + 1
            counts[self.mailbox] = count
            attempt.setdefault("kept_receipts", []).append(self.proof)
            if self.person:
                state.setdefault("delivery_copies", {})[self.person] = count
        self.count = count

    def reject(self) -> None:
        """Remove only the copy that the recipient refused."""
        with key_states(require_readable=True) as states:
            attempt = states.get("kept-attempt:" + self.notice)
            if not attempt or self.proof not in attempt.get("kept_receipts", []):
                return
            attempt.get("kept_receipts", []).remove(self.proof)
            counts = attempt.get("delivery_copies", {})
            counts[self.mailbox] -= 1
            state = states.get(self.key)
            if state and self.person and state.get("review_notices", {}).get(self.person) == self.notice:
                state.setdefault("delivery_copies", {})[self.person] = counts[self.mailbox]


_review_copy: ContextVar[ReviewCopy] = ContextVar("review_copy")


def _forward_relay_socket(listener: socket.socket, peer: socket.socket, stop: socket.socket,
                          attempt: ClaudeDeliveryAttempt, approved: Path,
                          expected: str, write: RelayRecipientWrite,
                          claim: DirectRelayClaim | NoDirectRelayClaim, *,
                          count_move_write: bool, acceptance: SendAcceptance,
                          review_batch: bool = False) -> RelayForward | unit_lookup.SocketUnavailable:
    """Forward the approved request on the connection that passed the owner check."""
    request_bytes = bytearray()

    def cap_recipient_write() -> None:
        timeout = peer.gettimeout()
        remaining = operation_deadline.remaining(math.inf if timeout is None else timeout)
        peer.settimeout(None if remaining == math.inf else remaining)

    with selectors.DefaultSelector() as reader:
        _ = reader.register(listener, selectors.EVENT_READ)
        _ = reader.register(stop, selectors.EVENT_READ)
        if all(key.fileobj is stop for key, _ in reader.select()):
            return write.state
        with listener.accept()[0] as connection:
            _ = reader.unregister(listener)
            connection.settimeout(peer.gettimeout())
            readers = {connection: peer, peer: connection}
            for incoming in readers:
                _ = reader.register(incoming, selectors.EVENT_READ)
            stopping = False
            while readers:
                ready = reader.select(0 if stopping else None)
                if not ready and stopping:
                    break
                for key, _ in ready:
                    if key.fileobj is stop:
                        _ = reader.unregister(stop)
                        stopping = True
                        continue
                    incoming = cast(socket.socket, key.fileobj)
                    outgoing = readers[incoming]
                    data = incoming.recv(65536)
                    if data and incoming is connection:
                        request_bytes.extend(data)
                        if len(request_bytes) > CLAUDE_RELAY_MAX_BYTES:
                            return RefusedRelayRequest("failed", "the relay request exceeds the Claude socket limit")
                        continue
                    if data:
                        outgoing.sendall(data)
                        continue
                    if incoming is connection:
                        if not request_bytes.endswith(b"\n"):
                            return write.state
                        matched = _matched_relay_payload(request_bytes, expected)
                        if isinstance(matched, RefusedRelayRequest):
                            return matched
                        payload = matched
                        tool_id = approved.read_text(encoding="utf-8").strip()
                        if not tool_id:
                            return RefusedRelayRequest("failed", "the relay tool call has no approval")
                        if isinstance(attempt.fallback_pane, HerdrPlace):
                            pane = _validate_fallback_pane(attempt, attempt.fallback_pane, peer.gettimeout() or 1.0)
                            if isinstance(pane, unit_lookup.SocketUnavailable):
                                return pane
                        check = unit_lookup.validate_claude_connection(peer, attempt.pid, attempt.started)
                        if isinstance(check, unit_lookup.SocketUnavailable):
                            return check
                        owner = _validate_attempt_recipient(attempt)
                        if isinstance(owner, unit_lookup.SocketUnavailable):
                            return owner

                        def finish_frame() -> unit_lookup.SocketUnavailable | None:
                            if attempt.director_group:
                                unavailable = _validate_attempt_recipient(attempt)
                                if isinstance(unavailable, unit_lookup.SocketUnavailable):
                                    return unavailable
                            try:
                                cap_recipient_write()
                            except TimeoutError as error:
                                return unit_lookup.SocketUnavailable(str(error))
                            if isinstance(acceptance, StaffTransportAcceptance):
                                acceptance.start()
                            if count_move_write:
                                write.send_request_bytes(peer, request_bytes)
                            else:
                                write.finish_frame(peer, request_bytes)
                            write.state = RelayRequestForwarded(tool_id, payload)
                            return None

                        if isinstance(claim, DirectRelayClaim):
                            # Leave the JSON frame incomplete until the claim records the final write.
                            frame_end = len(request_bytes.rstrip()) - 1
                            prefix = request_bytes[:frame_end]

                            def start_frame() -> unit_lookup.SocketUnavailable | None:
                                moved = _validate_attempt_recipient(attempt)
                                if isinstance(moved, unit_lookup.SocketUnavailable):
                                    return moved
                                cap_recipient_write()
                                if isinstance(acceptance, StaffTransportAcceptance):
                                    acceptance.start()
                                write.state = RelayPrefixOnly()
                                peer.sendall(prefix)
                                return None

                            destination = attempt.recipient
                            receipt: RelayTranscriptReceipt | NoRelayTranscriptReceipt = NoRelayTranscriptReceipt.UNAVAILABLE
                            if ((review_batch or claim.key.startswith(DIRECTOR_FALLBACK_PREFIX))
                                    and not isinstance(destination, RelayProcessRecipient)):
                                receipt = RelayTranscriptReceipt(session=conversation_recipient(destination).conversation,
                                                                 text=relay_batch_receipt_text(claim))
                            request_bytes = bytearray(request_bytes[frame_end:])
                            bounded = worker_lifecycle.effective_deadline() != math.inf
                            refused = mark_direct_relay_write(claim, receipt, start_frame,
                                                              finish_write=finish_frame if bounded else None)
                            if refused is not None:
                                return refused
                        if not isinstance(write.state, RelayRequestForwarded):
                            refused = finish_frame()
                            if refused is not None:
                                return refused
                    outgoing.shutdown(socket.SHUT_WR)
                    _ = reader.unregister(incoming)
                    del readers[incoming]
    return write.state


# The relay sockets' own parent under roots.system. TMPDIR can make a socket address too long.
RELAY_SOCKET_PARENT = "claude-send"
RELAY_SOCKET_LEAF = "delivery.sock"


@contextmanager
def _relay_proxy_directory() -> Generator[str]:
    """Remove the proxy directory when the sender closes its pipe or dies."""
    settings = conf.read_or_repository("build_folders", missing_keys_from_repository=True)
    parent = Path(settings.text("roots.system")).expanduser() / RELAY_SOCKET_PARENT
    parent.mkdir(mode=0o700, exist_ok=True)
    if not copy_record.is_private_folder(parent):
        raise OSError(f"{parent} must be a real folder of this user that no one else can write")
    program = """
import sys
from tempfile import TemporaryDirectory

with TemporaryDirectory(prefix="", dir=sys.argv[1]) as directory:
    print(directory, flush=True)
    sys.stdin.buffer.read()
"""
    with subprocess.Popen([sys.executable, "-I", "-S", "-c", program, str(parent)], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True, start_new_session=True) as cleanup:
        assert cleanup.stdout is not None
        directory = cast(TextIO, cleanup.stdout).readline().strip()
        if not directory:
            raise OSError("cannot create the private relay socket directory")
        yield directory


def _validate_attempt_recipient(attempt: ClaudeDeliveryAttempt) -> SocketAttemptValidated | unit_lookup.SocketUnavailable:
    recipient = attempt.recipient
    if isinstance(recipient, RelayProcessRecipient):
        if (sessions.process_start(attempt.pid) != attempt.started
                or not isinstance(live_relay_identity(attempt.pid, STATE / "relay_senders"), RelayIdentity)):
            return unit_lookup.SocketUnavailable("the relay process identity is unreadable")
    else:
        current = unit_lookup.current_claude_record(
            attempt.pid, attempt.started, conversation_recipient(recipient).conversation)
        if isinstance(current, unit_lookup.SocketUnavailable):
            return current
        if current["messagingSocketPath"] != attempt.socket:
            return unit_lookup.ClaudeOwnerMismatch("the Claude messaging socket changed before delivery")
        if attempt.director_group:
            try:
                membership = staff.authority_snapshot()
            except staff.StaffUnreadable as error:
                return unit_lookup.SocketUnavailable(str(error))
            conversation = conversation_recipient(recipient).conversation
            if not director_conversation_matches(attempt.director_group.owner, conversation, membership):
                return unit_lookup.ClaudeOwnerMismatch("the director who owns the conversation changed")
    if isinstance(attempt.staff_requirement, FixedStaffLookup):
        assert isinstance(recipient, StaffClaudeRecipient)
        staff_session = _current_staff_session(attempt.staff_requirement, ExpectedStaffSession(recipient.current.conversation))
        if isinstance(staff_session, RecipientLookupFailed):
            return unit_lookup.SocketUnavailable(staff_session.reason)
    return SocketAttemptValidated()


def _validate_fallback_pane(attempt: ClaudeDeliveryAttempt, place: HerdrPlace,
                            timeout: float) -> SocketAttemptValidated | unit_lookup.SocketUnavailable:
    from scripts.herdr import herdr

    recipient = attempt.recipient
    assert not isinstance(recipient, RelayProcessRecipient)
    try:
        report = herdr.Herdr(place.session).pane_session_report(place.pane, deadline=time.monotonic() + timeout)
    except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
        return unit_lookup.SocketUnavailable(f"cannot read the Claude pane report before delivery: {error}")
    if isinstance(report, herdr.ReportedAgentSession) and report.session_id != conversation_recipient(recipient).conversation:
        return unit_lookup.ClaudeOwnerMismatch("the Claude pane reports a different conversation")
    return SocketAttemptValidated()


def _bound_relay(message: Message, timeout: float, command: list[str], env: dict[str, str],
                 attempt: ClaudeDeliveryAttempt
                 ) -> RelayTransportResponse | unit_lookup.SocketUnavailable | Result:
    write = RelayRecipientWrite()
    try:
        check = _validate_attempt_recipient(attempt)
        if isinstance(check, unit_lookup.SocketUnavailable):
            return check
        peer = unit_lookup.connect_claude_socket(attempt.socket, attempt.pid, attempt.started,
                                                timeout=operation_deadline.remaining(min(timeout, 1.0)))
        if isinstance(peer, unit_lookup.ClaudeSocketPeerMismatch) and attempt.director_group:
            return ConfirmedSocketMiss("queued", peer.reason)
        if isinstance(peer, unit_lookup.SocketUnavailable):
            return peer
        with peer:
            check = _validate_attempt_recipient(attempt)
            if isinstance(check, unit_lookup.SocketUnavailable):
                return check
            with (_relay_proxy_directory() as directory,
                  socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener):
                private = Path(directory)
                # The short private path keeps SendMessage.to within its 300-character limit.
                proxy = str(private / RELAY_SOCKET_LEAF)
                target = replace(message, to=f"uds:{proxy}")
                approved = private / "approved"
                payload = agent_text(target, via_relay=True)
                settings = _relay_settings(private, target, payload, approved)
                listener.bind(proxy)
                listener.listen(1)
                cancel, stop = socket.socketpair()
                with cancel, stop, ThreadPoolExecutor(max_workers=1) as executor:
                    deadline = worker_lifecycle.effective_deadline()
                    count_move_write = isinstance(message.acceptance, MovePromptAcceptance) and message.key is None

                    def forward() -> RelayForward | unit_lookup.SocketUnavailable:
                        with operation_deadline.within(deadline):
                            return _forward_relay_socket(listener, peer, stop, attempt, approved, payload, write,
                                                         message.direct_relay_claim, count_move_write=count_move_write,
                                                         acceptance=message.acceptance,
                                                         review_batch=message.review_batch)

                    try:
                        forwarding = executor.submit(copy_context().run, forward)
                    except RuntimeError as error:
                        return _relay_transport_failure(write.state, f"cannot start the relay proxy thread: {error}")
                    try:
                        result = run([*command, "--settings", settings], relay_prompt(target), timeout, env, Path.home())
                    finally:
                        cancel.close()
                    try:
                        forwarded = forwarding.result()
                    except review_hold.DirectorReleaseLockBusy:
                        # The final frame never started. The next release can reclaim this attempt.
                        if isinstance(message.direct_relay_claim, DirectRelayClaim):
                            entry_id = message.direct_relay_claim.entry_id
                            write_atomic(relay_refusal_path(entry_id), entry_id, new_file_mode=0o600)
                        raise
                    except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
                        if isinstance(message.acceptance, OrdinarySendAcceptance) and not isinstance(error, (OSError, ValueError)):
                            raise
                        if isinstance(error, (staff.StaffRefused, ValueError)):
                            return RefusedRelayRequest("refused", str(error))
                        return _relay_transport_failure(write.state, f"cannot forward through the checked socket: {error}")
        if isinstance(forwarded, unit_lookup.SocketUnavailable):
            return forwarded
        return RelayTransportResponse(*result, target.to, forwarded)
    except review_hold.DirectorReleaseLockBusy:
        raise
    except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        if isinstance(message.acceptance, OrdinarySendAcceptance) and not isinstance(error, (OSError, ValueError)):
            raise
        if isinstance(error, (staff.StaffRefused, ValueError)):
            return RefusedRelayRequest("refused", str(error))
        return _relay_transport_failure(write.state, f"cannot relay through the checked socket: {error}")


def _relay_token_login(observed: RelayTransportResponse) -> mac_fallback_token.RelayLogin:
    from scripts.whoami.mac_fallback_token import RelayLogin

    events = [as_dict(loads(line)) for line in observed.stdout.splitlines()]
    for event in events:
        if event.get("type") == "assistant" and event.get("error") == "authentication_failed":
            return RelayLogin.FAILED
        if event.get("type") == "result" and event.get("is_error") is True:
            message = as_str(event.get("result"))
            if claude_login.reports_expiry(message) or message.casefold().startswith("api error: 401"):
                return RelayLogin.FAILED
    if any(event.get("type") == "assistant" and not event.get("error")
           and as_list(as_dict(event.get("message")).get("content")) for event in events):
        return RelayLogin.GOOD
    return RelayLogin.UNCONFIRMED


def _relay_sender_row(stamp: SenderStamp, membership: staff.StaffSnapshot | None = None) -> staff.StaffRow | NoStaffSender:
    owner = _relay_sender_staff.get()
    if isinstance(owner, NoStaffSender) and isinstance(stamp, UnavailableSender):
        return NoStaffSender()
    try:
        if membership is None:
            membership = staff.snapshot()
        if not isinstance(owner, NoStaffSender):
            member = membership.by_id(owner)
        elif isinstance(stamp, (ClaudeSender, CodexSender)):
            identity = stamp.session_id if isinstance(stamp, ClaudeSender) else stamp.thread_id
            member = membership.by_member_reference(identity)
        else:
            return NoStaffSender()
    except staff.StaffAbsent:
        return NoStaffSender()
    if member is None or member.kind == "session" or member.awaits_legacy_removal:
        return NoStaffSender()
    return member


def _shared_relay_account(groups: Container[str]) -> accounts.ClaudeLaunchAccount | accounts.LegacyHomeLaunch:
    """Use the showrunners account. A long run can hold an account that its team left (List 6204)."""
    from scripts.accounts import accounts

    if "showrunners" in groups:
        return accounts.account_for_group_launch("showrunner", resume=False)
    return _staff_relay_fallback()


def _staff_relay_fallback() -> accounts.ClaudeLaunchAccount | accounts.LegacyHomeLaunch:
    from scripts.accounts import accounts

    selected = accounts.account_for_unscoped_launch(os.environ)
    if isinstance(selected, accounts.LegacyHomeLaunch):
        accounts.check_claude_launch_credit(accounts.main_config_dir(), datetime.now(timezone.utc))
    return selected


def _relay_account(message: Message) -> accounts.ClaudeLaunchAccount | accounts.LegacyHomeLaunch:
    from scripts.accounts import accounts, role_map

    membership = message.relay_membership
    if membership is None and message.message_kind is review_hold.SessionMessageKind.USER_ANNOUNCEMENT:
        membership = staff.StaffSnapshot(())
    member = _relay_sender_row(message.relay_sender_stamp or message.stamp, membership)
    if isinstance(member, NoStaffSender):
        with role_map.stored_role_map():
            try:
                groups = accounts.read_role_map().groups
            except accounts.AccountsError:
                return _staff_relay_fallback()
            return _shared_relay_account(groups)

    reading = accounts.read_role_map(fresh=True)
    if not isinstance(reading.provenance, role_map.CurrentRoleMap):
        raise accounts.AccountsError("accounts: the current role map is unavailable")
    if is_test_kind(member.kind):
        label = accounts.profile_preview_account(reading, "claude", "showrunners", test_role=True).label
        _ = accounts.prepare_claude_launch(label, resume=False)
        return accounts.NamedAccount(label, accounts.claude_account_dir(label))
    role = base_kind(member.kind)
    with role_map.supplied_role_map(reading):
        if role == "worker":
            route = reading.workers_claude
            if not isinstance(route, role_map.NamedWorkersClaudeAccount) or datetime.now(timezone.utc) >= route.until:
                return _shared_relay_account(reading.groups)
            selected = accounts.claude_workers_account(route.label)
        else:
            group: role_map.ClaudeGroup = ("units" if role == "unit" else "producers" if role == "producer" else "showrunners")
            if role_map.effective_claude_group(reading.groups, group) not in reading.groups:
                return _staff_relay_fallback()
            if role in ("unit", "showrunner"):
                return accounts.account_for_group_launch(role, resume=False)
            selected = accounts.role_account("producer")
        _ = accounts.prepare_claude_launch(selected.label, resume=False)
        return selected


def relay(message: Message, timeout: float) -> Result:
    from scripts.lib import models_registry
    attempt = message.claude_attempt
    if not isinstance(attempt, ClaudeDeliveryAttempt):
        return RecipientNotReached("failed", "no Claude delivery attempt was selected")
    if not TYPE_CHECKING:
        from scripts.accounts import accounts
        from scripts.whoami.account import named_account_environment

    with ExitStack() as resources:
        try:
            claude = claude_binary()
            if claude is None:
                return RecipientNotReached("queued", "no claude binary found")
            try:
                selected = _relay_account(message)
            except (accounts.AccountsError, staff.StaffUnreadable) as error:
                return RefusedRelayRequest("refused", str(error))
            # Omit the caller's Claude session variables, including its messaging socket.
            env = {name: value for name, value in os.environ.items() if not name.startswith("CLAUDE")}
            if not isinstance(selected, accounts.LegacyHomeLaunch):
                env.update(named_account_environment(selected.dir))
            model = models_registry.claude_model(MODEL, env)
            tools = "SendMessage"
            command = [claude, "-p", "--model", model, "--permission-mode", PERMISSION_MODE, "--permission-prompts", "none",
                       "--tools", tools, "--allowedTools", tools,
                       "--setting-sources", "",
                       "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence",
                       "-n", relay_session_name(message.sender), "--output-format", "stream-json", "--verbose"]
            # SSH cannot open the Mac keychain. The relay uses the token from gpg-agent.
            try:
                token_made = mac_fallback_token.prepare_child(env)
                relay_env = models_registry.agent_environment(env)
            except mac_fallback_token.TokenDecryptFailed:
                return RecipientNotReached("queued", f"gpg-agent is cold on {machine()}: run github-warmup there")
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                return RecipientNotReached("failed", f"cannot prepare the relay: {error}")
            command = [str(Path(__file__).resolve().parents[1] / "lib/py"), "-c", RELAY_EXEC,
                       str(STATE / "relay_senders"), message.sender, sender_native_id(message.stamp),
                       *command]
            helper = resources.enter_context(session_folder.helper_launch(relay_env))
        except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
            if isinstance(message.acceptance, OrdinarySendAcceptance):
                raise
            return RecipientNotReached("failed", f"cannot prepare the relay: {error}")
        try:
            observed = _bound_relay(message, timeout, command, helper, attempt)
        except DeliveryReservationLost:
            if isinstance(message.direct_relay_claim, DirectRelayClaim):
                claim_message = replace(message, to=message.direct_relay_claim.recipient)
                cancel_unpublished_postmaster_claim(claim_message, message.direct_relay_claim.entry_id)
            raise
    if isinstance(observed, unit_lookup.ClaudeSocketAbsent):
        return ConfirmedSocketMiss("queued", observed.reason)
    if isinstance(observed, unit_lookup.SocketUnavailable):
        reason = observed.reason
        if _transient_socket_error(reason) or reason.endswith("is unreadable"):
            return RelayNotStarted("failed", observed.reason)
        return UnverifiedRecipient("failed", observed.reason)
    if isinstance(observed, Result):
        return observed
    code, out, err = observed.code, observed.stdout, observed.stderr
    mac_token_relay = isinstance(token_made, datetime)
    mac_announcement = mac_token_relay and message.message_kind is review_hold.SessionMessageKind.USER_ANNOUNCEMENT
    if mac_announcement:
        observed = replace(observed, tool_output=RelayToolOutput.OMIT)
    login = _relay_token_login(observed) if mac_token_relay else mac_fallback_token.RelayLogin.UNCONFIRMED
    claim = message.direct_relay_claim
    fallback = isinstance(claim, DirectRelayClaim) and claim.key.startswith(DIRECTOR_FALLBACK_PREFIX)
    result = read_relay(observed, agent_text(message, via_relay=True), summary=relay_summary(message),
                        review_delivery=message.review_delivery or fallback,
                        staff_delivery=isinstance(message.acceptance, StaffTransportAcceptance),
                        review_batch=message.review_batch)
    if isinstance(result, CheckedRelayAcceptance):
        _save_transport_proof(message.acceptance, "accepted")
    if isinstance(result, CheckedRelayAcceptance) and isinstance(message.direct_relay_claim, DirectRelayClaim):
        try:
            record_sent(message.direct_relay_claim.key, message.direct_relay_claim.recipient, lambda: message.text, message.result_context)
        except review_hold.MessageStateBusy as error:
            if attempt.director_group:
                raise DirectorReceiptBusy(message.direct_relay_claim.key, message, error) from error
            raise
    if not mac_token_relay:
        try:
            raw = STATE / "relay" / f"{file_name(message.to)}.jsonl"
            raw.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(raw, out + err)
        except OSError as error:
            print(f"message relay log: {error}", file=sys.stderr)
    if isinstance(result, CheckedRelayAcceptance):
        if mac_token_relay:
            return Result("sent", "the relay confirmed delivery")
        return Result("sent", result.detail)
    if code is None:
        if isinstance(result, RefusedRelayRequest):
            return result
        if isinstance(observed.forward, RelayRequestForwarded) and not isinstance(result, UncertainRelayDelivery):
            return (result._replace(detail="the relay did not confirm delivery")
                    if mac_token_relay and not mac_announcement else result)
        return _relay_transport_failure(observed.forward, f"relay timed out after {timeout:g} s")
    if mac_announcement:
        if login is mac_fallback_token.RelayLogin.FAILED and isinstance(observed.forward, RelayRequestNotForwarded):
            return result._replace(detail="Mac relay login failed")
        events = (as_dict(loads(line)) for line in reversed(out.splitlines()))
        error_text = one_line(next((as_str(event.get("result")) for event in events
                                    if event.get("type") == "result" and event.get("is_error") is True), ""))
        if error_text:
            return result._replace(detail=f"relay exit {code}: {result.detail}: {error_text}")
        return result._replace(detail=f"relay exit {code}: {result.detail}") if code else result
    if mac_token_relay:
        return result._replace(detail="the relay did not confirm delivery")
    if result.outcome == "queued" and code != 0:
        return result._replace(detail=f"relay exit {code}: {result.detail}; {one_line(err, 200)}")
    return result


def _unique_message_owner(conversation: str, registry: sessions.RegistryRead, candidates: list[sessions.SessionRecord]
                          ) -> _message_proof.MessageOwnerProof:
    generations = {(row["pid"], row.get("procStart", "")) for row in candidates}
    if registry.unreadable or len(generations) != 1:
        return _message_proof.StrictOwnerProof.REQUIRED
    pid, started = next(iter(generations))
    if not started:
        return _message_proof.StrictOwnerProof.REQUIRED
    for entry in registry.entries:
        row = entry.record
        if row["sessionId"] != conversation:
            continue
        other_pid, other_started = row["pid"], row.get("procStart", "")
        if (other_pid, other_started) == (pid, started):
            continue
        if not other_started or not isinstance(
                sessions.process_liveness(other_pid, other_started), sessions.SessionNotLive):
            return _message_proof.StrictOwnerProof.REQUIRED
    return _message_proof.ProvedMessageOwner(conversation=conversation, pid=pid, start=started)


def _ordinary_claude_delivery_plan(message: Message, mailbox: ClaudeMailbox, registry: sessions.RegistryRead,
                                   records: list[sessions.SessionRecord]) -> RelayPlan:
    """Queue a staff message when the owner check fails."""
    plan = _claude_delivery_plan(message, mailbox, registry, records)
    if isinstance(plan, ClaudeRoutingFailed) and isinstance(mailbox, StaffClaudeRecipient):
        return SessionIdWithoutLiveRecipient(mailbox, socket_fault=plan.failure.reason)
    return plan


def _claude_delivery_plan(message: Message, mailbox: ClaudeMailbox, registry: sessions.RegistryRead,
                          records: list[sessions.SessionRecord]) -> RelayPlan:
    conversation = conversation_recipient(mailbox).conversation
    candidates = [record for record in records if record["sessionId"] == conversation]
    message_owner = _unique_message_owner(conversation, registry, candidates)
    with _message_proof.message_lookup(message_owner):
        checked = unit_lookup.checked_conversation(conversation, registry=registry, probe_address=False)
    if isinstance(checked, unit_lookup.ClaudeArgvUnavailable):
        try:
            _ = staff.native_id(conversation)
        except staff.StaffRefused as error:
            return ClaudeRoutingFailed(unit_lookup.SocketUnavailable(str(error)))
        registered = [item.record for item in registry.entries if item.record["sessionId"] == conversation]
        if registry.unreadable or len(candidates) != 1 or candidates != registered:
            return ClaudeRoutingFailed(unit_lookup.SocketUnavailable(checked.reason))
        candidate = candidates[0]
        started = candidate.get("procStart", "")
        path = candidate["messagingSocketPath"]
        if candidate["pid"] != checked.pid or not started or not path:
            return ClaudeRoutingFailed(unit_lookup.SocketUnavailable(checked.reason))
        attempt = ClaudeDeliveryAttempt(mailbox, checked.pid, started, path, fallback_pane=checked.place)
        return RelayAttempt(replace(message, to=f"uds:{path}", claude_attempt=attempt))
    if isinstance(checked, unit_lookup.UnknownUnit):
        return ClaudeRoutingFailed(unit_lookup.SocketUnavailable(checked.reason))
    if isinstance(checked, unit_lookup.ProvedAbsentUnit):
        if registry.unreadable:
            return ClaudeRoutingFailed(unit_lookup.SocketUnavailable("the Claude registry is unreadable"))
        if candidates:
            return ClaudeRoutingFailed(unit_lookup.SocketUnavailable("the routing snapshot names an owner that could not be proved"))
        return SessionIdWithoutLiveRecipient(mailbox)
    generation = checked.generation
    claude = checked.owner.claude if isinstance(checked.owner, unit_lookup.LabeledSession) else checked.owner
    if not isinstance(claude, unit_lookup.LiveClaude) or not isinstance(generation, session_staff.ProvedProcessGeneration):
        return ClaudeRoutingFailed(unit_lookup.SocketUnavailable("the conversation has no proved Claude process generation"))
    paths = {row["messagingSocketPath"] for row in candidates
             if row["pid"] == generation.pid and row.get("procStart", "") == generation.started}
    if len(paths) != 1:
        return ClaudeRoutingFailed(unit_lookup.ClaudeOwnerMismatch("the proved Claude owner differs from the routing snapshot"))
    path = paths.pop()
    if not path:
        if registry.unreadable:
            return ClaudeRoutingFailed(unit_lookup.SocketUnavailable("the Claude registry is unreadable"))
        return SessionIdWithoutLiveRecipient(mailbox, generation, "the owner has no messaging socket")
    attempt = ClaudeDeliveryAttempt(mailbox, generation.pid, generation.started, path)
    return RelayAttempt(replace(message, to=f"uds:{path}", claude_attempt=attempt))


def relay_plan(message: Message, registry: sessions.RegistryRead, records: list[sessions.SessionRecord],
               membership: staff.StaffSnapshot, mailbox: ClaudeMailbox | NoRelayReplyMailbox) -> RelayPlan | NativeRelayReply:
    """Bind delivery to the conversation and process in the routing snapshot."""
    if message.to.startswith("uds:"):
        return _socket_delivery_plan(message, registry, records, membership, mailbox)
    if isinstance(mailbox, NoRelayReplyMailbox):
        return ClaudeRoutingFailed(unit_lookup.SocketUnavailable("no Claude conversation was selected at routing"))
    return _ordinary_claude_delivery_plan(message, mailbox, registry, records)


def _postmaster_recipient(attempt: RelayAttempt, records: list[sessions.SessionRecord],
                          membership: staff.StaffSnapshot) -> postmaster.PostmasterRecipient:
    # The postmaster consumer does not check the recipient's process generation.
    del attempt, records, membership
    return postmaster.RecipientNotInRegistry()


def deliver_codex(
    message: Message,
    recipient: CodexSessionRecipient | CodexPaneRecipient,
    timeout: float,
    *,
    selection: RecipientSelection,
    review_recipient: str = "",
    pane_repeat: timedelta | None = None,
    pane_aliases: tuple[str, ...] = (),
    delivery_id: str = "",
) -> Result:
    text = agent_text(message)
    if isinstance(selection, FixedStaffLookup):
        current = _current_staff_session(selection, ExpectedStaffSession(recipient.thread_id))
        if isinstance(current, RecipientLookupFailed):
            if isinstance(selection.owner, staff.StaffOwner):
                return RecipientNotReached("failed", current.reason)
            return Result("failed", current.reason)
    if isinstance(recipient, CodexPaneRecipient):
        return _deliver_codex_pane(message, recipient, text, timeout, repeat=pane_repeat,
                                   logical_recipient=review_recipient, aliases=pane_aliases)
    state = codex_daemon.client_attached(recipient.daemon, recipient.thread_id,
                                         deadline=time.monotonic() + timeout / 2)
    if state is codex_daemon.ClientPresence.ABSENT:
        return RelayNotStarted("failed", f"{recipient.address} waits for a Codex client", arrival=state)
    if isinstance(state, codex_daemon.UnknownClient):
        state = replace(state, recipient=recipient.address)
    if message.review_batch and message.key is not None:
        key = message.key
        digest = hashlib.sha256(json.dumps((key, review_recipient)).encode()).hexdigest()
        target = CodexBatchQueueTarget(thread=recipient.thread_id, message_id=f"message-review-{digest}",
                                       text=text, socket=str(recipient.daemon.socket))
        queued = _queue_codex_batch(message, recipient, key, target, timeout, state)
        if isinstance(queued, codex_daemon.Queued):
            review_hold.batch_event(STATE, key, "codex-queue", target["thread"], entry_id=target["message_id"])
            record_once(key)
        elif isinstance(queued, codex_daemon.QueueUnconfirmed):
            return CodexBatchPending("pending", queued.reason, arrival=queued.arrival)
        else:
            refuse_codex_batch_submission(key)
    elif delivery_id or ((message.review_delivery or message.once_per_key) and message.key is not None):
        queue_key = (delivery_id or message.key, review_recipient)
        if isinstance(message.acceptance, StaffTransportAcceptance):
            queue_key = (*queue_key, message.acceptance.reservation.attempt.token)
        digest = hashlib.sha256(json.dumps(queue_key).encode()).hexdigest()
        queued = _queue_codex_message(message, recipient, text, timeout, message_id=f"message-review-{digest}")
    else:
        queued = codex_daemon.queue(recipient.daemon, recipient.thread_id, text, timeout=timeout,
                                    message_id=f"message-{uuid.uuid4().hex}")
    arrival = state if queued.arrival is codex_daemon.ClientPresence.UNCHECKED else queued.arrival
    if isinstance(queued, codex_daemon.QueueUnconfirmed):
        return UncertainRelayDelivery("failed", queued.reason, arrival=arrival)
    if isinstance(queued, codex_daemon.Queued):
        detail = f"queued on Codex session {recipient.name}"
        if isinstance(arrival, codex_daemon.UnknownClient):
            detail += ". " + arrival.warning
        return Result("sent", detail, arrival=arrival)
    acceptance = message.acceptance
    never_submitted = isinstance(acceptance, StaffTransportAcceptance) and not acceptance.started
    if isinstance(queued, codex_daemon.QueueTimedOut):
        reason = f"timed out after {queued.seconds:g} s"
        if isinstance(acceptance, MovePromptAcceptance):
            failure = UncertainRelayDelivery if queued.submitted else Result
            return failure("failed", reason, arrival=arrival)
        if not queued.submitted:
            return RelayNotStarted("failed", reason, arrival=arrival)
        return UncertainRelayDelivery("failed", f"Codex queue acceptance is unconfirmed after {queued.seconds:g} s",
                                       arrival=arrival)
    if isinstance(queued, codex_daemon.QueueDisconnected):
        return RelayTransportFailure("failed", queued.reason, arrival=arrival)
    if never_submitted:
        return RecipientNotReached("failed", queued.reason, arrival=arrival)
    return Result("failed", queued.reason, arrival=arrival)


def _queue_codex_batch(message: Message, recipient: CodexSessionRecipient, key: str, target: CodexBatchQueueTarget,
                       timeout: float, state: codex_daemon.Arrival) -> codex_daemon.QueueResult:
    """Save the final check with the attempt. Retry only after a complete miss."""
    def save(arrival: codex_daemon.Arrival) -> None:
        target["arrival"] = codex_daemon.encode_arrival(arrival)
        mark_batch_submitting(key, {"codex_batch_queue": target})

    def submit() -> codex_daemon.QueueResult:
        result = _queue_codex_message(message, recipient, target["text"], timeout, message_id=target["message_id"],
                                      before_request=codex_daemon.Submission(state, save))
        if isinstance(result, (codex_daemon.Queued, codex_daemon.QueueUnconfirmed, codex_daemon.QueueTimedOut)):
            if result.arrival is codex_daemon.ClientPresence.UNCHECKED:
                result = replace(result, arrival=state)
            if isinstance(result, codex_daemon.QueueTimedOut) and result.submitted:
                return codex_daemon.QueueUnconfirmed(f"Codex queue acceptance is unconfirmed after {timeout:g} s", result.arrival)
        return result

    queued = submit()
    if isinstance(queued, codex_daemon.QueueUnconfirmed):
        receipt = codex_batch_queue_received(target, timeout=timeout)
        if receipt is codex_daemon.BatchReceipt.RECEIVED:
            return codex_daemon.Queued(queued.arrival)
        if receipt is codex_daemon.BatchReceipt.ABSENT:
            state = codex_daemon.client_attached(recipient.daemon, recipient.thread_id,
                                                 deadline=time.monotonic() + timeout / 2)
            if state is codex_daemon.ClientPresence.ABSENT:
                return codex_daemon.QueueDisconnected(f"{recipient.address} waits for a Codex client", arrival=state)
            queued = submit()
    return queued


def _queue_codex_message(message: Message, recipient: CodexSessionRecipient, text: str, timeout: float, *,
                         message_id: str, before_request: codex_daemon.Submission | None = None) -> codex_daemon.QueueResult:
    acceptance = message.acceptance
    if not isinstance(acceptance, StaffTransportAcceptance):
        return codex_daemon.queue(recipient.daemon, recipient.thread_id, text, timeout=timeout, message_id=message_id,
                                  before_request=before_request)

    def request_starts(arrival: codex_daemon.Arrival) -> None:
        acceptance.start()
        if before_request is not None:
            before_request.start(arrival)

    initial = before_request.arrival if before_request else codex_daemon.ClientPresence.UNCHECKED
    queued = codex_daemon.queue(recipient.daemon, recipient.thread_id, text, timeout=timeout, message_id=message_id,
                               before_request=codex_daemon.Submission(initial, request_starts))
    if isinstance(queued, codex_daemon.Queued):
        acceptance.save_proof("accepted")
    return queued


def _deliver_codex_pane(message: Message, recipient: CodexPaneRecipient, text: str, timeout: float, *,
                        repeat: timedelta | None, logical_recipient: str, aliases: tuple[str, ...]) -> Result:
    # Keep the pane reserved while the prompt can still change the key record.
    with delivery_turn(replace(message, to=recipient.claim_recipient.value), codex_pane=True) as acquired:
        if not acquired:
            return Result("pending", CODEX_PANE_UNCONFIRMED)
        return _submit_codex_pane(message, recipient, text, timeout, repeat=repeat,
                                  logical_recipient=logical_recipient, aliases=aliases)


def _release_codex_pane_claim(key: str, recipient: StableRecipient, started: datetime, error: Exception, *,
                             acceptance: SendAcceptance = ORDINARY_SEND_ACCEPTANCE) -> Result:
    try:
        _forget_delivery(key, recipient.value, started)
    except OSError as release_error:
        return Result("failed", f"{error}. Cannot release the Codex pane claim: {release_error}")
    failure = RecipientNotReached if isinstance(acceptance, StaffTransportAcceptance) else Result
    return failure("failed", str(error))


def _submit_codex_batch_pane(key: str, recipient: CodexPaneRecipient, text: str, timeout: float,
                             acceptance: SendAcceptance) -> Result:
    from scripts.herdr import pane_reader
    from scripts.lib.script_envelope import script_prompt

    prompt = script_prompt(f"{text}\n\nBatch receipt: {key}")
    target = CodexBatchPaneTarget(thread=recipient.thread_id, text=prompt)
    before_prompt = partial(mark_batch_submitting, key, {"codex_batch_pane": target})
    try:
        if isinstance(acceptance, StaffTransportAcceptance):
            _prompt_pane(recipient.place, prompt, target=recipient.thread_id, timeout=timeout,
                         before_prompt=before_prompt, acceptance=acceptance)
        else:
            _prompt_pane(recipient.place, prompt, target=recipient.thread_id, timeout=timeout,
                         before_prompt=before_prompt)
    except DeliveryReservationLost:
        refuse_codex_batch_submission(key)
        raise
    except pane_reader.HerdrCommandNotStarted as error:
        _save_transport_proof(acceptance, "rejected")
        refuse_codex_batch_submission(key)
        return Result("failed", str(error))
    except (herdr_types.HerdrFailure, OSError) as error:
        return CodexBatchPending("pending", str(error) or CODEX_PANE_UNCONFIRMED)
    _save_transport_proof(acceptance, "accepted")
    review_hold.batch_event(STATE, key, "codex-pane", recipient.thread_id)
    record_once(key)
    return Result("sent", f"{recipient.address} at {recipient.place.session}:{recipient.place.pane}")


def _submit_codex_pane(message: Message, recipient: CodexPaneRecipient, text: str, timeout: float, *,
                       repeat: timedelta | None, logical_recipient: str, aliases: tuple[str, ...]) -> Result:
    """Save the key claim before the pane can receive the prompt."""
    from scripts.herdr import pane_reader

    key = message.key
    if message.review_batch and key is not None:
        return _submit_codex_batch_pane(key, recipient, text, timeout, message.acceptance)
    identity = recipient.claim_recipient
    started = now()
    expires = None if repeat is None else (started + repeat).isoformat()
    attempt = PendingDelivery(started=started.isoformat(), limit_seconds=timeout, codex_pane_unconfirmed=True,
                              codex_pane_expires_at=expires)
    if message.once_per_key:
        attempt["once_per_key"] = True
    if logical_recipient:
        attempt["codex_pane_logical_recipient"] = logical_recipient
    try:
        reservation = claim(message, identity, repeat, started, delivery_limit=timeout,
                            postmaster_recipient=identity.value, legacy_aliases=(logical_recipient, *aliases),
                            codex_pane_attempt=attempt)
    except (OSError, ValueError) as error:
        if key is not None and isinstance(error, AtomicDurabilityUnconfirmed):
            return _release_codex_pane_claim(key, identity, started, error, acceptance=message.acceptance)
        return Result("pending", f"Cannot verify the Codex pane delivery record: {error}")
    if isinstance(reservation, RepeatAccepted):
        return reservation.skipped()
    if isinstance(reservation, RelayTriesExhausted):
        return Result("failed", reservation.reason)
    if isinstance(reservation, RepeatPending):
        return Result("pending", reservation.reason)
    confirmation_error = ""
    try:
        if isinstance(message.acceptance, StaffTransportAcceptance):
            _prompt_pane(recipient.place, text, target=recipient.thread_id, timeout=timeout,
                         acceptance=message.acceptance)
        else:
            _prompt_pane(recipient.place, text, target=recipient.thread_id, timeout=timeout)
    except DeliveryReservationLost as error:
        if key is not None:
            _ = _release_codex_pane_claim(key, identity, started, error)
        raise
    except (herdr_types.HerdrFailure, OSError) as error:
        if isinstance(error, pane_reader.HerdrCommandNotStarted):
            _save_transport_proof(message.acceptance, "rejected")
        if key is None:
            return Result("failed", str(error))
        if isinstance(error, pane_reader.HerdrCommandNotStarted):
            return _release_codex_pane_claim(key, identity, started, error, acceptance=message.acceptance)
        confirmation_error = str(error) or CODEX_PANE_UNCONFIRMED
    else:
        _save_transport_proof(message.acceptance, "accepted")
    if key is not None:
        try:
            accepted = _settle_codex_pane_claim(key, identity, attempt, message, confirmed=not confirmation_error)
        except (OSError, ValueError) as error:
            return UncertainRelayDelivery("pending", f"Cannot save the Codex pane acceptance: {error}")
        if confirmation_error:
            return UncertainRelayDelivery("pending", f"{CODEX_PANE_UNCONFIRMED}: {confirmation_error}")
        if not accepted:
            return UncertainRelayDelivery("pending", "The Codex pane claim changed before acceptance could be saved.")
    return Result("sent", f"{recipient.address} at {recipient.place.session}:{recipient.place.pane}")


def action_arguments(action: UserAction) -> list[str]:
    if isinstance(action, ActionRequired):
        return ["--action", action.text]
    return ["--no-action"]


def reviewed_failure(stdout: str, original: FailedPush, *,
                     prefix: str = "pushover: reviewed JSON: ", machine: str = "",
                     remote_record: bool = False) -> FailedPush:
    for line in stdout.splitlines():
        if not line.startswith(prefix):
            continue
        record = as_dict(loads(line.removeprefix(prefix)))
        title, body = record.get("title"), record.get("body")
        action = parse_user_action(optional_str(record.get("action")), record.get("action") is None)
        if isinstance(title, str) and isinstance(body, str) and isinstance(action, (ActionRequired, NoActionRequired)):
            source = record.get("held_source")
            identity = record.get("held_identity")
            hold: RevisionHold = (HeldRevision(source, identity, machine)
                                  if isinstance(source, str) and source and isinstance(identity, str) and identity
                                  else NO_HELD_REVISION)
            reviewed = record.get("reviewed") is True if remote_record else record.get("reviewed") is not False
            need = record.get("need") if remote_record else original.need
            if need not in ("note", "decision", "blocked"):
                need = original.need
            session = record.get("session")
            if isinstance(session, str):
                body = session_prefix(SessionLine(session)) + body
            return FailedPush(title, action, body, hold, reviewed=reviewed, need=need, held=record.get("held") is True,
                              text_id=as_str(record.get("text_id")) or original.text_id,
                              sender=as_str(record.get("sender")) or original.sender)
        return original
    return original


def user(message: Message, need: Need, action: UserAction, timeout: float, *, answerable: bool = False,
         text_id: str = "", values: tuple[str, ...] = (), due: str = "",
         reference: push_reference.PushReference = push_reference.NO_REFERENCE, remote_forward: bool = False,
         silence_policy: silence.SilencePolicy = silence.SilencePolicy.KEEP_DURING_SILENCE, user_asked: bool = False) -> Result:
    """Reach the user. The channel is this function's business alone."""
    from scripts.whoami import token_expiry
    if text_id in token_expiry.ALERT_IDS and not push_texts.approval_date(text_id):
        return Result("refused", "the token alert template needs current approval")
    key = ["--key", message.key] if message.key else []
    selected_priority = decision_priority.priority(need, due)
    command = [sys.executable, str(USER_CHANNEL), "--priority", selected_priority, "--source", message.sender, *key,
               *(["--answerable"] if answerable else []), *action_arguments(action), message.summary, message.text]
    if text_id:
        command = [sys.executable, str(USER_CHANNEL), "--priority", selected_priority, "--source", message.sender, *key,
                   "--text-id", text_id, *(["--answerable"] if answerable else [])]
        for value in values:
            command.extend(["--value", value])
    if silence_policy == silence.SilencePolicy.SEND_THROUGH_SILENCE:
        command[2:2] = ["--through-silence"]
    if user_asked:
        command[2:2] = ["--user-asked"]
    if due:
        command[2:2] = ["--due", due]
    if reference["kind"] != "none":
        command[2:2] = ["--push-reference", json.dumps(reference)]
    if remote_forward:
        command[2:2] = ["--ssh-forwarded-reference"]
    code, out, err = run(command, "", timeout)
    if code == 6:
        failed = reviewed_failure(out, FailedPush(message.summary, action, message.text, need=need, held=True, text_id=text_id, sender=message.sender))
        return Result("held", "not sent, failed review: " + (err.removeprefix("pushover: not sent: ").strip() or "review failed"), failed)
    if code == 5:
        return Result("replaced", "a newer version replaced this push; nothing was sent")
    if code == 4:
        return Result("held", err.removesuffix("\n") or out.removesuffix("\n"))
    if code == 0:
        if out.startswith("pushover: skipped: "):
            return Result("skipped", out.removeprefix("pushover: skipped: ").removesuffix("\n"))
        kept = next((line.removeprefix("pushover: kept: ") for line in out.splitlines()
                     if line.startswith("pushover: kept: ")), "")
        for line in out.splitlines():
            if line.startswith("pushover: reviewed JSON: "):
                record = as_dict(loads(line.removeprefix("pushover: reviewed JSON: ")))
                if record.get("sent_despite_failed_review") is True:
                    if text_id:
                        template_fix_notice(record)
                    rules = record.get("failed_rules", [])
                    if not kept:
                        return Result("sent", "to the user, sent despite failed review: " + str(rules))
        if kept:
            return Result("kept", f"for the user: {kept}; it goes out when silence ends")
        before, separator, sent = out.partition("pushover: sent as rewritten:\n")
        del before
        return Result("sent", "to the user, rewritten:\n" + sent.removesuffix("\n") if separator else "to the user")
    why = one_line(err or out) or ("timed out" if code is None else f"exit {code}")
    if code == 2 and f"{REFUSED_BEFORE_SENDING}:" in err:
        return Result("refused", why)
    failed = reviewed_failure(out, FailedPush(message.summary, action, message.text, need=need, text_id=text_id, sender=message.sender))
    return Result("failed", failure_detail(f"the user was not reached: {why}", failed), failed)


class TemplateFixErrorRecord(TypedDict):
    time: str
    text_id: str
    error: str


def template_fix_notice(record: dict[str, object]) -> None:
    """Launch one session notice per template per day without waiting for another claim."""
    from scripts.notify import review
    text_id = as_str(record.get("text_id"))
    if not text_id or push_texts.user_specified(text_id):
        return
    directory = review.state_path() / "template-fixes"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        text_key = hashlib.sha256(text_id.encode()).hexdigest()
        key = now().astimezone(user_zone()).date().isoformat() + "-" + text_key
        stamp = directory / key
        with (directory / (text_key + ".lock")).open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            if stamp.exists():
                return
            text = "Fix registry push " + text_id + " today: it was sent despite failed review.\n" + json.dumps(record, ensure_ascii=False)
            command = [str(Path(__file__).resolve().parents[1] / "lib/py"), str(Path(__file__).resolve()), "template-fix-deliver", text_id, text]
            # Delivery and its error record run in the detached child.
            _ = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
            write_atomic(stamp, text_id)
    except OSError as error:
        print(f"send.py: template fix notice failed for {text_id}: {error}", file=sys.stderr)
        log_template_fix_error(text_id, str(error))


def log_template_fix_error(text_id: str, error: str) -> None:
    from scripts.notify import review
    try:
        review.state_path().mkdir(parents=True, exist_ok=True)
        with (review.state_path() / "template-fix-errors.jsonl").open("a", encoding="utf-8") as output:
            entry: TemplateFixErrorRecord = {"time": now().isoformat(), "text_id": text_id, "error": error}
            _ = output.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def deliver_template_fix(text_id: str, text: str) -> None:
    """Record recipient refusals as well as transport failures, with no retry."""
    from scripts.production import duty_alert

    try:
        recipient = duty_alert.recipient(staff.Duty.TEMPLATE_FIX_NOTICES)
        command = [sys.executable, str(Path(__file__).resolve()), "--to", recipient.address, "--from", "push template review",
                   "--summary", "Fix push template " + text_id, "--text", recipient.message(text)]
        code, out, err = run(command, "", send_budget.seconds())
        if code != 0:
            log_template_fix_error(text_id, (err or out).strip() or ("timed out" if code is None else f"exit {code}"))
    except (OSError, ValueError) as error:
        log_template_fix_error(text_id, str(error))


def recipient_report(errors: str) -> tuple[str, str]:
    """Internal forwards report their resolved address without owning another log row."""
    receiver = ""
    diagnostics: list[str] = []
    for line in errors.splitlines():
        if line.startswith("SEND_RECIPIENT: "):
            receiver = line.removeprefix("SEND_RECIPIENT: ")
        else:
            diagnostics.append(line)
    return receiver, "\n".join(diagnostics)


def receive_parked_message(body: str) -> int:
    """Save one peer message for the next normal queue read. A lost reply must not duplicate it."""
    entry = _queued_message(loads(body))
    if (entry is None or "SSH_CONNECTION" not in os.environ or entry.get("kept_after_busy")
            or not entry["to"].startswith((STAFF_PREFIX, SESSION_PREFIX, CODEX_PREFIX))):
        print("REFUSED parked message")
        return EXIT["refused"]
    receipt = entry.get("kept_id", "")
    if not re.fullmatch("[0-9a-f]{32}", receipt) or _saved_mailbox_key(entry) != "peer:" + receipt:
        print("REFUSED parked message")
        return EXIT["refused"]
    _ = entry.pop("peer_host", None)
    entry["stable_recipient"] = entry["to"]
    key = "parked-peer:" + receipt
    with locked():
        states = read_key_states(require_readable=True)
        prior = states.get("peer-results", {"last": {}}).get("peer_results", {}).get(receipt)
        if prior in (None, "limit") and not states.get(key, {"last": {}}).get("once_accepted"):
            path = queue_path(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            _write_queue(path, [_new_queue_row(entry)])
            sync_folder(path.parent)
            record_once_locked((key,), states=states)
    print("PARKED " + receipt)
    return 0


def transfer_parked_peer(identity: staff.StaffId) -> bool:
    """Transfer this timer's parked message. Keep the source until the peer confirms storage."""
    path = queue_path(identity)
    for row in _read_queue_rows(path):
        if not isinstance(row, ReadableQueueRow):
            continue
        entry = row.message
        if ("peer_host" not in entry or entry.get("kept_after_busy") or "kept_id" not in entry
                or _saved_mailbox_key(entry) != identity):
            continue
        body = row.raw.decode("utf-8")
        code, out, _ = peer_reach.run(entry["peer_host"], [REMOTE + " receive-parked"],
                                      lambda command: run(command, body, delivery_timeout()))
        if code == EXIT["refused"] and out.strip() == "REFUSED parked message":
            sender_notice = entry.copy()
            _ = sender_notice.pop("director_id", None)
            queue_delivery_notice(sender_notice, staff.authority_snapshot(), "could not receive the transfer")
            entry["reason"] = f"refused by {entry['peer_host']}"
            del entry["peer_host"]
            with locked():
                current = _read_queue_rows(path)
                for index, saved in enumerate(current):
                    if saved.raw == row.raw:
                        current[index] = _new_queue_row(entry)
                        _rewrite_queue(path, current)
                        break
            continue
        if code != 0 or out.strip() != "PARKED " + entry["kept_id"]:
            return False
        with locked():
            current = _read_queue_rows(path)
            if row in current:
                current.remove(row)
                _rewrite_queue(path, current)
                sync_folder(path.parent)
    return True


class ArchivedRemoteReply(UncertainRelayDelivery):
    """The peer can still confirm this archived reply."""


class ArchivedReply(Result):
    """The reader needs the path of the archived socket reply."""


def reply_without_notice(message: Message, started: datetime, membership: staff.StaffSnapshot | None = None) -> Result | None:
    if not message.socket_reply or not isinstance(message.stamp, UnavailableSender):
        return None
    sender = message.sender
    if membership is None:
        membership = staff.snapshot()
    if sender not in ("", USER, "send.py", message.to) and isinstance(resolve_staff_recipient(sender, membership), staff.StaffRow):
        return None
    archive = STATE / "undelivered-replies" / f"{uuid.uuid4().hex}.jsonl"
    reason = "The reply has no address for a delivery notice."
    _write_queue(archive, [_new_queue_row(_queue_entry(message, reason, started))])
    _save_transport_proof(message.acceptance, "rejected")
    return ArchivedReply("failed", f"{reason} Archived the reply in {archive}")


def remote(message: Message, host: str, options: Options) -> Result:
    """Forward delivery and queue ownership; this invocation owns its accounting."""
    selection = options.selection
    target = selection.to if isinstance(selection, FixedStaffLookup) else message.to
    forwarded = ["--no-accounting", "--report-recipient", "--here", "--to", target, "--from", message.sender, "--summary", message.summary,
                 "--timeout", f"{options.timeout:g}"]
    if isinstance(selection, FixedStaffLookup):
        forwarded += ["--recipient-kind", selection.kind]
    if options.owner_generation:
        forwarded += ["--owner-generation", str(options.owner_generation)]
    peer_receipt = ""
    if isinstance(message.result_context, dict):
        forwarded += ["--result-context", json.dumps(message.result_context)]
    if message.to != USER:
        if options.kept_entry is not None and result_transport(options.kept_entry):
            peer_receipt = result_peer_key(message.to, options.kept_entry["key"] or "", message.text)
        elif isinstance(message.result_context, dict) or (message.key or "").startswith(RESULT_HANDOFF):
            peer_receipt = result_peer_key(message.to, message.key or "", message.text)
        elif options.kept_entry is not None:
            peer_receipt = options.kept_entry.get("kept_id", "") or options.delivery_id
        elif options.director_release and message.key:
            peer_receipt = message.key
        else:
            peer_receipt = uuid.uuid4().hex
        forwarded += ["--peer-receipt", peer_receipt, "--prior-copies", str(options.prior_copies)]
    if options.kept_entry is not None or options.director_release:
        forwarded += ["--forwarded-kept"]
    if options.delivery_id:
        forwarded += ["--delivery-id", options.delivery_id]
    if options.broadcast_retry:
        forwarded += ["--broadcast-retry"]
    forwarded += ["--forwarded-sender-stamp", sender_native_id(message.stamp)]
    relay_staff = _relay_sender_staff.get()
    if not isinstance(relay_staff, NoStaffSender) and message.to != USER:
        forwarded += ["--forwarded-relay-staff", relay_staff]
    if isinstance(options.selection, ForwardedConversation):
        forwarded += ["--forwarded-conversation"]
    if options.skip_closed:
        forwarded += ["--skip-closed"]
    if message.to != USER:
        forwarded += ["--forwarded-shown-sender", message.shown_sender]
        if options.urgent:
            forwarded += ["--urgent"]
        if options.message_kind is review_hold.SessionMessageKind.USER_ANNOUNCEMENT:
            forwarded += ["--announcement"]
    if options.human:
        forwarded += ["--human"]
    # The local receipt identifies the queue attempt. The peer still owns the original once-only key.
    peer_key = message.key
    if options.kept_entry is not None and "peer_host" in options.kept_entry and queued_once(options.kept_entry):
        peer_key = options.kept_entry["key"]
    if peer_key is not None:
        forwarded += ["--key", peer_key]
        if options.once_per_key:
            forwarded += ["--once-per-key"]
        if isinstance(options.recipient_identity, LogicalRecipientIdentity):
            forwarded += ["--recipient-key", options.recipient_identity.name]
    if message.to == USER:
        forwarded += ["--need", options.need]
        if options.silence_policy == silence.SilencePolicy.SEND_THROUGH_SILENCE:
            forwarded += ["--through-silence"]
        if options.user_asked:
            forwarded += ["--user-asked"]
        if options.reference["kind"] != "none":
            forwarded += ["--push-reference", json.dumps(options.reference)]
        if options.due:
            forwarded += ["--due", options.due]
        if options.need == "blocked":
            # This host refused a push with no clear step and keeps its --clears-when record.
            forwarded += ["--self-clearing"]
        if options.text_id:
            forwarded += ["--text-id", options.text_id]
            for value in options.values:
                forwarded += ["--value", value]
        if options.answerable:
            forwarded += ["--answerable"]
        if isinstance(options.action, NoUserRecipient):
            raise AssertionError("a user message must state its action")
        forwarded += action_arguments(options.action)
    if options.review_delivery:
        forwarded += ["--review-delivery"]
        if options.retry_words:
            forwarded += ["--retry-words"]
    if options.repeat_minutes is not None:
        forwarded += ["--repeat-minutes", f"{options.repeat_minutes:g}"]
    elif message.to == USER and options.need == "blocked" and message.key is not None:
        # This host's claim holds the emergency's lifetime window; the run on host must not apply it again.
        forwarded += ["--repeat-minutes", "0"]
    arrival_warning = message.to != USER and message.message_kind is review_hold.SessionMessageKind.ARRIVAL_WARNING
    remote_command = f"{'CLAUDE_PID= ' if message.to == USER else ''}{REMOTE} {shlex.join(forwarded)}"
    once_key = message.key if options.once_per_key and options.kept_entry is None and not options.director_release else None
    first_attempt = False
    if once_key is not None:
        destination = OnceRemoteDestination(host=host, recipient=target)
        with key_states() as states:
            state = states.setdefault(once_key, {"last": {}})
            previous = state.get("once_remote")
            if previous is not None and previous != destination:
                return Result("pending", ONCE_REMOTE_UNCONFIRMED)
            first_attempt = previous is None
            state["once_remote"] = destination
    budget = send_budget.remote_seconds(options.timeout)
    command_line = remote_command + " --arrival-warning" if arrival_warning else remote_command
    code, out, err = peer_reach.run(host, [command_line], lambda command: run(command, message.text, budget))
    if arrival_warning and code == 2 and "send.py: error: unrecognized arguments: --arrival-warning" in err.splitlines():
        code, out, err = peer_reach.run(host, [remote_command], lambda command: run(command, message.text, budget))
    if (isinstance(message.result_context, dict) and code == 2
            and any(": error: unrecognized arguments: --result-context " in line for line in err.splitlines())):
        # An old peer can deliver the body. Only this sender can keep the stop policy.
        index = forwarded.index("--result-context")
        del forwarded[index:index + 2]
        attempt = uuid.uuid4().hex
        forwarded[forwarded.index("--peer-receipt") + 1] = attempt
        for flag in ("--key", "--delivery-id"):
            if flag in forwarded:
                forwarded[forwarded.index(flag) + 1] = attempt
        if "--forwarded-kept" not in forwarded:
            forwarded.append("--forwarded-kept")
        code, out, err = peer_reach.run(host, [f"{REMOTE} {shlex.join(forwarded)}"],
                                        lambda command: run(command, message.text, budget))
        legacy = send_outcome(code, out)
        if isinstance(legacy, UnconfirmedSendOutcome) or legacy.header.outcome != "sent" or "KEPT_COPY_SUBMITTED" in err.splitlines():
            return Result("retry", f"The older peer on {host} did not confirm delivery.")
        peer_receipt = attempt
    receiver, err = recipient_report(err)
    ambiguous = "SEND_RECIPIENT_AMBIGUOUS" in err.splitlines()
    missing = "SEND_RECIPIENT_MISSING" in err.splitlines() and options.failure_log is not None
    if code == 2 and (ambiguous or missing):
        reason = (f"on {host}: {out.removeprefix('REFUSED: ').rstrip()}" if ambiguous
                  else f"no staff row or live session for {target!r} on {host}")
        print(f"send.py: {reason}", file=sys.stderr)
        if first_attempt and once_key is not None:
            with key_states() as states:
                _ = states[once_key].pop("once_remote", None)
        return UnknownPeerRecipient("refused", reason)
    if options.kept_entry is not None or options.director_release:
        if "KEPT_COPY_LIMIT" in err.splitlines():
            return DeliveryLimitReached("retry", "the peer submitted the last permitted copy")
        if "KEPT_COPY_SUBMITTED" in err.splitlines():
            return UncertainRelayDelivery("failed", "the peer submitted a copy without a receipt")
        if "KEPT_SOCKET_DENIED" in err.splitlines():
            return KeptLookupMiss("retry", "the peer reports EACCES")
        if "KEPT_SOCKET_MISSING" in err.splitlines():
            return KeptLookupMiss("retry", "the peer reports no messaging socket")
        if "KEPT_LOOKUP_MISS" in err.splitlines():
            return KeptLookupMiss("retry", "the peer could not locate the recipient")
        if "KEPT_SESSION_OFFLINE" in err.splitlines():
            return KeptRecipientOffline("retry", "the peer reports that the session is not live")
        if isinstance(send_outcome(code, out), UnconfirmedSendOutcome):
            return Result("retry", f"no submission report from {host}")
    error_lines = err.splitlines()
    if peer_receipt and "KEPT_COPY_SUBMITTED" in error_lines:
        return UncertainRelayDelivery("pending", f"on {host}: the peer submitted a copy without a receipt")
    repeat_guard_held = REPEAT_GUARD_REPORT in error_lines
    if repeat_guard_held:
        err = "\n".join(line for line in error_lines if line != REPEAT_GUARD_REPORT)
    failure: FailureText = NO_FAILED_PUSH
    if message.to == USER and "send.py: failed push JSON: " in err:
        if isinstance(options.action, NoUserRecipient):
            raise AssertionError("a user message must state its action")
        failure = reviewed_failure(err, FailedPush(message.summary, options.action, message.text, need=options.need, text_id=options.text_id, sender=message.sender),
                                   prefix="send.py: failed push JSON: ", machine=host, remote_record=True)
    outcome = send_outcome(code, out)
    if isinstance(outcome, UnconfirmedSendOutcome):
        why = one_line(err or out) or ("timed out" if code is None else f"exit {code}")
        # The lifecycle and detached result handlers check their own receipts after a lost reply.
        managed_result = (message.sender == "detached-runs" and message.key is None
                          or isinstance(message.result_context, dict))
        if (peer_receipt and not options.review_delivery and not options.skip_closed and not managed_result
                and _pause_delivery(message) is PauseDelivery.ORDINARY
                and not isinstance(message.acceptance, MovePromptAcceptance)):
            queued_at = now()
            if (no_notice := reply_without_notice(message, queued_at)) is not None:
                # Keep the peer receipt open until the peer confirms delivery.
                notice = keep_for_reader(options.to, message.sender, message.text, no_notice.detail,
                                         failure_receipt(options, message.sender, message.text), staff.snapshot(), context=message.result_context)
                return ArchivedRemoteReply("pending", notice.detail)
            owner = "peer:" + peer_receipt
            enqueue(replace(message, to=target), f"ssh {host}: {why}", queued_at, recipient=StableRecipient(owner),
                    order=new_queue_order(), kept_after_busy=True, peer_host=host)
            _ = review_hold.request_kept_delivery(staff.StaffId(owner))
            return QueuedHandoff("kept", f"the message for {target} waits for {host}")
        if isinstance(failure, FailedPush) and failure.held:
            return Result("held", f"ssh {host}: {why}", failure)
        if message.to == USER:
            return UnconfirmedPush("failed", f"ssh {host}: {why}", failure)
        if options.skip_closed and (code in (None, 255) or isinstance(parse_outcome(out), NoOutcomeHeader)):
            return UncertainRelayDelivery("pending", f"ssh {host}: {why}", failure)
        return UncertainRelayDelivery("failed", f"ssh {host}: {why}", failure)
    parsed = outcome.header
    if peer_receipt.startswith("run-result-v1:") and (
            parsed.outcome == "sent" or parsed.outcome == "kept" and parsed.wait in (HandoffWait.RESUME, HandoffWait.BATCH)):
        if "RESULT_RECEIVED " + peer_result_proof(target, peer_receipt, message.text) not in error_lines:
            return Result("retry", "The peer did not confirm the complete result.")
    if parsed.outcome == "absent" and not options.skip_closed:
        return Result("failed", f"ssh {host}: unexpected ABSENT result")
    detail = parsed.detail
    arrival = codex_daemon.reported_arrival(err)
    if options.broadcast_retry and parsed.outcome == "skipped" and detail == BROADCAST_RECIPIENT_CHANGED:
        return Result("skipped", detail, failure, receiver)
    if options.delivery_id:
        if parsed.outcome == "skipped" and is_once_accepted_skip(detail):
            return forwarded_handoff("skipped", detail, parsed.wait, failure, receiver)._replace(
                arrival=arrival, not_arrived=parsed.not_arrived)
        if parsed.outcome == "pending" and detail.startswith(_staff_delivery_uncertainty(options.delivery_id)):
            return Result("pending", detail, failure, receiver)
    if once_key is not None:
        if parsed.outcome == "skipped" and is_once_accepted_skip(detail):
            return Result("skipped", ONCE_ACCEPTED, failure, receiver, arrival=arrival)
        if parsed.outcome in ("kept", "queued") and not detail.startswith(DURABLE_ACCEPTANCE):
            return UncertainRelayDelivery("failed", f"on {host}: no durable acceptance receipt", failure, receiver)
        if parsed.outcome in ("failed", "refused", "held", "closed", "absent"):
            if not detail.startswith(BEFORE_ACCEPTANCE):
                return UncertainRelayDelivery("failed", f"on {host}: {detail}", failure, receiver)
            if first_attempt:
                with key_states() as states:
                    state = states.get(once_key)
                    if state is not None:
                        _ = state.pop("once_remote", None)
    if parsed.payload:
        detail += "\n" + parsed.payload
    if parsed.outcome == "held" and repeat_guard_held:
        return RepeatGuardHeld("held", f"on {host}: {detail}", failure, receiver)
    result = forwarded_handoff(parsed.outcome, f"on {host}: {detail}", parsed.wait, failure, receiver)
    return result._replace(arrival=arrival, not_arrived=parsed.not_arrived)


def forwarded_handoff(outcome: Outcome, detail: str, wait: HandoffWait | None,
                      failure: FailureText, receiver: str) -> Result:
    if wait is HandoffWait.RESUME:
        return PauseHandoff(outcome, detail, failure, receiver)
    if wait is HandoffWait.BATCH:
        return BatchHandoff(outcome, detail, failure, receiver)
    if wait is HandoffWait.QUEUED:
        return QueuedHandoff(outcome, detail, failure, receiver)
    return Result(outcome, detail, failure, receiver)


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def user_failure(message: Message, action: MessageUserAction, result: Result, need: Need, text_id: str = "") -> Result:
    if isinstance(action, NoUserRecipient):
        raise AssertionError("a user message must state its action")
    failed = result.failure
    if isinstance(failed, NoFailedPush):
        failed = FailedPush(message.summary, action, message.text, need=need, text_id=text_id, sender=message.sender)
    result = result._replace(outcome="held" if failed.held else "failed", detail=failure_detail(result.detail, failed), failure=failed)
    try:
        pid = os.environ.get("CLAUDE_PID", "")
        if not pid:
            return result
        record = as_dict(loads((SESSIONS / f"{pid}.json").read_text(encoding="utf-8")))
        session_id = as_str(record.get("sessionId"))
        if session_id and Path(session_id).name == session_id and session_id not in (".", ".."):
            entry: FailedPushRecord = {"time": time.time(), "title": failed.title,
                "action": failed.action.text if isinstance(failed.action, ActionRequired) else None,
                "body": failed.body, "message": failed.message, "fallback": failed.text,
                "reviewed": failed.reviewed, "need": failed.need, "held": failed.held,
                "text_id": failed.text_id, "sender": failed.sender}
            if isinstance(failed.hold, HeldRevision):
                entry["held_source"] = failed.hold.source
                entry["held_identity"] = failed.hold.identity
                entry["held_machine"] = failed.hold.machine
            directory = Path(os.environ.get("NOTIFY_STATE_DIR", str(Path.home() / ".local/state/notify"))) / "failed"
            directory.mkdir(parents=True, exist_ok=True)
            with (directory / ".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                write_atomic(directory / f"{session_id}.json", json.dumps(entry))
    except OSError as error:
        print(f"send.py: could not write fallback marker: {error}", file=sys.stderr)
    return result


def own_session_name() -> str:
    """The name of the Claude session this runs under, or "" when there is none."""
    try:
        record = as_dict(loads((SESSIONS / f"{os.environ['CLAUDE_PID']}.json").read_text(encoding="utf-8")))
    except (KeyError, OSError):
        return ""
    return as_str(record.get("name"))


DEFAULT_SENDER = "send.py in "


def default_sender() -> str:
    """send.py, and the Claude session it runs under when there is one."""
    name = own_session_name()
    return DEFAULT_SENDER + name if name else "send.py"


def auto_mode_values(values: dict[str, str], commands: list[str], sender: str) -> dict[str, str]:
    """Prepare the sender, command count, and waits clause for the catalog."""
    if not sender:
        raise ValueError(AUTO_MODE_TEXT + " is sent by a Claude session: its sender is that session's name,"
                         + " and this run has no session record")
    given = set(values)
    required = {"session", "machine"}
    allowed = required | {"waits", "rule"}
    if not required <= given or not given <= allowed:
        raise ValueError(AUTO_MODE_TEXT + " takes --value session, machine, command, and optional waits and rule;"
                         + f" missing {sorted(required - given)}; extra {sorted(given - allowed)}")
    if not commands or not all(command.strip() for command in commands):
        raise ValueError(AUTO_MODE_TEXT + ": give each refused command as its own --value command=..., none empty")
    waits = values.get("waits", "").strip().rstrip(".")
    if typed_texts(waits) or named_places(waits):
        raise ValueError(AUTO_MODE_TEXT + ": waits says only what waits; it tells the user to type nothing"
                         + " and names no pane or session. The Action line says what the user does")
    count = len(commands)
    return values | {"sender": sender, "count": str(count), "noun": "command" if count == 1 else "commands",
                     "waits": rca.one_line(waits)}


def template_values(options: Options) -> dict[str, str]:
    """The --value key=value pairs of a template push, by key."""
    return {key: item for key, _, item in (value.partition("=") for value in options.values)}


def mac_locked_check(clears_when: str) -> str:
    """The clear check that a mac.locked push stores.

    It passes when the Mac switch enabled.mac is off, or when the caller's check passes.
    """
    scripts = Path(__file__).resolve().parents[1]
    off = shlex.join([str(scripts / "lib/py"), str(scripts / "mac_test/mac_test.py"), "off-on-purpose"])
    return f"{off} || {shlex.join(['/bin/sh', '-c', clears_when])}"


def paid_credits_values(text_id: str, values: dict[str, str], session: str, named: str | None) -> dict[str, str]:
    """The quota.paid_credits or quota.paid_credits_queued values with the sender filled: this session's own
    name. A script with no session record names itself with --value sender or --from (a remote send forwards both)."""
    sender = session or values.get("sender", "") or named or ""
    if not sender.strip():
        raise ValueError(text_id + " needs a sender: send it from a Claude session, or name the script with --from")
    return values | {"sender": sender}


def needs_go_values(values: dict[str, str], sender: str) -> dict[str, str]:
    """Use the session's own name as the sender."""
    from scripts.notify.pushover import validate_needs_go_values

    if not sender:
        raise ValueError(NEEDS_GO_TEXT + " is sent by a Claude session: its sender is that session's name,"
                         + " and this run has no session record")
    if "sender" in values:
        raise ValueError(NEEDS_GO_TEXT + " takes no --value sender: it is this session's own name")
    validate_needs_go_values(values)
    return values | {"sender": sender}


def reports_auto_mode_refusal(text: str) -> bool:
    return AUTO_MODE_REPORT.search(text) is not None and AUTO_MODE_REFUSAL.search(text) is not None


def refusal_report(options: Options) -> rca.Report:
    """Give the RCA case the original commands and the waits clause. No alert went out, so the case has no key."""
    values = template_values(options)
    waits = values["waits"]
    return rca.Report(values["session"], values["machine"], "auto_mode", options.commands,
                      waits=waits[:1].upper() + waits[1:], source=options.sender or "")


def record_refusal(options: Options) -> Result:
    """Open the root cause case of a refused command. It sends no push (List 659)."""
    _ = rca.open_case(refusal_report(options), defer_owner=True)
    return Result("skipped", AUTO_MODE_RECORDED)


def wrong_template(options: Options, shown: str) -> str | None:
    """The hold detail when a user push tells in free text what a registered template carries, else None."""
    if options.to != USER or options.user_asked:
        return None
    registered_text = bool(options.text_id) and not push_texts.agent_written(options.text_id)
    if options.text_id != AUTO_MODE_TEXT and reports_auto_mode_refusal(shown):
        return AUTO_MODE_HELD
    if not registered_text and PAID_CREDITS_REPORT.search(shown) is not None:
        return PAID_CREDITS_HELD
    if not registered_text and NEEDS_GO_REPORT.search(shown) is not None:
        return NEEDS_GO_HELD
    return None


def attr(args: argparse.Namespace, name: str) -> object:
    return getattr(args, name)  # pyright: ignore[reportAny]


def optional_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def optional_float(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


def parse(argv: list[str]) -> Options:
    parser = argparse.ArgumentParser(prog="send.py",
                                     description=(
                                         "Send one message to a roster name, uds:<path>, "
                                         "session:<id>, codex:<thread id>, or user. "
                                         "Use worker:<unit>/<worker> for a pane worker. "
                                     ),
                                     formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog="Also: send.py ack KEY | reopen KEY | pending [NAME]\n\n"
                                     + "HELD Go request: Open the ask with the_list.py ask.\n"
                                     + "Then send session.needs_go with the List item number.\n\n"
                                     + "Registered pushes a session or script sends with --text-id:\n"
                                     + "\n".join(f"  {text_id}: {use}" for text_id, use in SESSION_TEMPLATES.items()))
    _ = parser.add_argument(
        "--to",
        required=True,
        help=(
            "a roster name, uds:<path>, session:<id>, "
            "codex:<thread id>, or user. "
            "Use worker:<unit>/<worker> for a pane worker. "
        ),
    )
    _ = parser.add_argument("--recipient-kind", choices=get_args(staff.Kind),
                            help="require a current staff row of this kind at the fixed staff ID in --to")
    _ = parser.add_argument("--owner-generation", type=int, default=0, help=argparse.SUPPRESS)
    _ = parser.add_argument("--result-context", default=OrdinaryMessage.ORDINARY, help=argparse.SUPPRESS)
    _ = parser.add_argument("--peer-receipt", default="", help=argparse.SUPPRESS)
    _ = parser.add_argument("--prior-copies", type=int, default=0, help=argparse.SUPPRESS)
    _ = parser.add_argument("--forwarded-kept", action="store_true", help=argparse.SUPPRESS)
    _ = parser.add_argument("--delivery-id", default="", help=argparse.SUPPRESS)
    _ = parser.add_argument("--broadcast-notice", default="", help=argparse.SUPPRESS)
    _ = parser.add_argument("--broadcast-retry", action="store_true", help=argparse.SUPPRESS)
    _ = parser.add_argument("--urgent", action="store_true", help="send without the message group delay")
    _ = parser.add_argument("--announcement", dest="message_kind", action="store_const",
                            const=review_hold.SessionMessageKind.USER_ANNOUNCEMENT,
                            default=review_hold.SessionMessageKind.ORDINARY, help=argparse.SUPPRESS)
    _ = parser.add_argument("--arrival-warning", dest="message_kind", action="store_const",
                            const=review_hold.SessionMessageKind.ARRIVAL_WARNING, help=argparse.SUPPRESS)
    _ = parser.add_argument("--skip-closed", action="store_true", help="return CLOSED for a closed Codex worker or ABSENT for a confirmed missing Codex thread")
    _ = parser.add_argument("--text-id", default="", help="registered script push")
    _ = parser.add_argument("--value", action="append", default=[], help="registry template key=value")
    _ = parser.add_argument("--answerable", action="store_true", help=argparse.SUPPRESS)
    _ = parser.add_argument("--through-silence", action="store_true", help="to `user`: send during silence with the same review and priority")
    _ = parser.add_argument("--user-asked", action="store_true", help="Send a requested nate.adhoc push as written.")
    _ = parser.add_argument("--from", dest="sender", help="the sender name the recipient sees")
    _ = parser.add_argument("--human", action="store_true", help="the message was written by a person, including a verbatim human relay")
    _ = parser.add_argument("--no-accounting", action="store_true", help=argparse.SUPPRESS)
    _ = parser.add_argument("--review-delivery", action="store_true", help=argparse.SUPPRESS)
    _ = parser.add_argument("--retry-words", action="store_true",
                            help="Retry saved review words for this recipient after the copy limit.")
    _ = parser.add_argument("--review-ask", help=argparse.SUPPRESS)
    _ = parser.add_argument("--report-recipient", action="store_true", help=argparse.SUPPRESS)
    _ = parser.add_argument("--forwarded-shown-sender", help=argparse.SUPPRESS)
    _ = parser.add_argument("--forwarded-sender-stamp", help=argparse.SUPPRESS)
    _ = parser.add_argument("--forwarded-relay-staff", help=argparse.SUPPRESS)
    _ = parser.add_argument("--forwarded-conversation", action="store_true", help=argparse.SUPPRESS)
    _ = parser.add_argument("--summary", help="SendMessage's short label, default the first line; the title to `user`")
    _ = parser.add_argument("--priority", choices=("0", "1", "2"), help=argparse.SUPPRESS)
    _ = parser.add_argument("--need", choices=list(CHANNEL_PRIORITY), default="note",
                            help="to `user`: what they must do (default note: nothing)")
    _ = parser.add_argument("--question", default="", help="the open question record for decision.choices")
    _ = parser.add_argument("--push-reference", default="", help=argparse.SUPPRESS)
    _ = parser.add_argument("--due", default="", help="decision deadline in ISO 8601 with an explicit offset")
    _ = parser.add_argument("--action", help="to `user`: what the user does")
    _ = parser.add_argument("--no-action", action="store_true", help="to `user`: nothing is needed")
    clears = parser.add_mutually_exclusive_group()
    _ = clears.add_argument("--clears-when", metavar="CMD",
                            help="to `user` with --need blocked: a shell command that exits 0 when the cause is fixed;"
                            + " the push is then cancelled")
    _ = clears.add_argument("--self-clearing", action="store_true", help=argparse.SUPPRESS)
    _ = parser.add_argument("--key", help=("names the message for --repeat-minutes, ack and the queue. During silence,"
                                           + " replacement matches the sender, key and Question reference."))
    _ = parser.add_argument("--recipient-key", help="stable logical recipient for keyed deduplication across address changes")
    repeat = parser.add_mutually_exclusive_group()
    _ = repeat.add_argument("--repeat-minutes", type=float,
                            help="skip a delivered or kept send with --key inside this window; failed sends do not count")
    _ = repeat.add_argument("--once-per-key", action="store_true",
                            help="accept one session message for the unique key in --key")
    location = parser.add_mutually_exclusive_group()
    _ = location.add_argument("--machine", help="deliver from a configured machine alias or host name")
    _ = location.add_argument("--here", action="store_true", help="resolve and deliver only here")
    _ = parser.add_argument("--timeout", type=float, default=delivery_timeout(), help=f"delivery seconds (default {delivery_timeout():g})")
    body = parser.add_mutually_exclusive_group()
    _ = body.add_argument("--text")
    _ = body.add_argument("--file")
    args = parser.parse_args(argv)
    raw_context = attr(args, "result_context")
    if isinstance(raw_context, str):
        try:
            args.result_context = read_result_context(cast(object, json.loads(raw_context)))
        except ValueError as error:
            if not as_str(attr(args, "peer_receipt")).startswith("run-result-v1:"):
                parser.error(str(error))
            # The peer must retry a result with an invalid policy.
            args.result_context = OrdinaryMessage.ORDINARY
    forwarded_stamp = optional_str(attr(args, "forwarded_sender_stamp"))
    relay_staff = optional_str(attr(args, "forwarded_relay_staff"))
    if relay_staff is not None and forwarded_stamp is None:
        parser.error("--forwarded-relay-staff needs --forwarded-sender-stamp")
    origin: RuntimeSender | ForwardedSender = RuntimeSender()
    if forwarded_stamp is not None:
        if attr(args, "here") is not True:
            parser.error("--forwarded-sender-stamp needs --here")
        if "SSH_CONNECTION" not in os.environ:
            parser.error("--forwarded-sender-stamp needs an SSH receive environment (SSH_CONNECTION)")
        try:
            origin = ForwardedSender(read_sender_stamp(forwarded_stamp),
                                     staff.StaffId(relay_staff) if relay_staff else NoStaffSender())
        except ValueError as error:
            parser.error(str(error))
    to = as_str(attr(args, "to"))
    text_id = as_str(attr(args, "text_id"))
    try:
        reference = push_reference.admission_reference(text_id, as_str(attr(args, "question")), as_str(attr(args, "push_reference")),
            remote_forward=isinstance(origin, ForwardedSender))
    except (OSError, ValueError) as error:
        usage_error(str(error).replace("\n", " "))
    if reference["kind"] == "question" and attr(args, "key") is None:
        args.key = "question:" + reference["path"]
    raw_values = cast(list[str], attr(args, "value"))
    # Only auto_mode.refused repeats a key: one command value for each refused command.
    commands: list[str] = []
    if text_id:
        if to != USER:
            parser.error("--text-id goes with --to user")
        from scripts.notify import push_texts
        values: dict[str, str] = {}
        for value in raw_values:
            key, separator, item = value.partition("=")
            if separator and key == "command" and text_id == AUTO_MODE_TEXT:
                commands.append(item)
                continue
            if not separator or key in values:
                parser.error("--value needs distinct key=value pairs")
            values[key] = item
        try:
            if text_id in (AUTO_MODE_TEXT, NEEDS_GO_TEXT):
                if attr(args, "sender") is not None or attr(args, "machine") is not None:
                    parser.error(text_id + " takes no --from or --machine: it goes from this session's own name and machine")
                sender = own_session_name()
                values = (auto_mode_values(values, commands, sender) if text_id == AUTO_MODE_TEXT
                          else needs_go_values(values, sender))
                raw_values = [f"{key}={item}" for key, item in values.items()]
            elif text_id in (PAID_CREDITS_TEXT, PAID_CREDITS_QUEUED_TEXT):
                values = paid_credits_values(text_id, values, own_session_name(), optional_str(attr(args, "sender")))
                raw_values = [f"{key}={item}" for key, item in values.items()]
        except ValueError as error:
            parser.error(str(error))
        if text_id == AUTO_MODE_TEXT:
            # A refusal record sends no push, so it has no title, action or need of its own.
            if as_str(attr(args, "need")) != "note" or attr(args, "clears_when") is not None:
                parser.error(AUTO_MODE_TEXT + " sends no push: it takes no --need or --clears-when. " + AUTO_MODE_RECORDED)
            args.summary, args.text = f'{values["session"]}: {values["count"]} {values["noun"]} refused', values["waits"]
            args.sender, args.no_action = values["sender"], True
        else:
            try:
                # The List host adds the Go text. Render the title and session here for send accounting.
                preview = ({key: values[key] for key in ("sender", "session", "item")} | {"what": ""}
                           if text_id == NEEDS_GO_TEXT else values)
                rendered = push_texts.render(text_id, **preview)
                # A value must not give a second action: the Action line is the one thing the user does.
                conflicts = action_conflicts(rendered.action, rendered.body)
                if conflicts:
                    raise ValueError(text_id + " gives a second action: " + "; ".join(conflicts))
            except ValueError as error:
                parser.error(str(error))
            args.summary, args.text = rendered.title, session_prefix(rendered.session) + rendered.body
            args.need = "blocked" if as_str(attr(args, "need")) == "blocked" else rendered.need
            args.action = rendered.action.text if isinstance(rendered.action, ActionRequired) else None
            args.no_action = isinstance(rendered.action, NoActionRequired)
            args.sender = optional_str(attr(args, "sender")) or rendered.sender
            if text_id == "github.keys_cold":
                args.key = "github.keys_cold:" + values["machine"]
                if attr(args, "self_clearing") is not True:
                    args.clears_when = "github-warm-status"
    elif raw_values:
        parser.error("--value needs --text-id")
    priority = optional_str(attr(args, "priority"))
    if priority is not None:
        args.need = {"0": "note", "1": "decision", "2": "blocked"}[priority]
    due = as_str(attr(args, "due"))
    try:
        _ = decision_priority.read_due(due)
    except ValueError as error:
        parser.error(str(error))
    if due and (to != USER or attr(args, "need") != "decision"):
        parser.error("--due needs --to user and --need decision")
    action_text = optional_str(attr(args, "action"))
    no_action = attr(args, "no_action") is True
    if to != USER:
        if attr(args, "through_silence") is True:
            parser.error("--through-silence must go with --to user")
        if attr(args, "user_asked") is True:
            parser.error("--user-asked must go with --to user")
        if attr(args, "answerable") is True:
            parser.error("--answerable goes with --to user")
        if action_text is not None or no_action:
            parser.error("--action and --no-action go with --to user")
        action: MessageUserAction = NoUserRecipient()
    else:
        parsed_action = parse_user_action(action_text, no_action)
        if isinstance(parsed_action, ActionRefused):
            parser.error(f"{parsed_action.reason}. {FIX}")
        if isinstance(parsed_action, ActionUnstated):
            parser.error(FIX)
        action = parsed_action
    kind = optional_str(attr(args, "recipient_kind"))
    selection: RecipientSelection = RosterLookup(to)
    if attr(args, "forwarded_conversation") is True:
        if not isinstance(origin, ForwardedSender) or not re.fullmatch(r"session:[\w-]+", to):
            parser.error("--forwarded-conversation needs a forwarded session address")
        selection = ForwardedConversation(to)
    if kind is not None:
        if to == USER or isinstance(selection, ForwardedConversation):
            parser.error("--recipient-kind requires a fixed staff ID in --to")
        selection = FixedStaffLookup(staff.StaffId(to), cast(staff.Kind, kind))
    host = optional_str(attr(args, "machine"))
    if host is not None:
        mapped = machine_routes.machine_alias(host)
        if isinstance(mapped, machine_routes.MachineNameRefused):
            parser.error(mapped.reason)
        host = mapped.alias
    forwarded_sender = optional_str(attr(args, "forwarded_shown_sender"))
    if forwarded_sender is not None and (attr(args, "here") is not True or not forwarded_sender):
        parser.error("--forwarded-shown-sender needs --here and nonempty sending-machine display text")
    scope: RecipientResolutionScope = (
        NamedMachine(host) if host is not None else
        LocalOnly() if attr(args, "here") is True else LocalThenPeer()
    )
    get = {name: attr(args, name) for name in Options._fields
           if name not in {"action", "selection", "scope", "values", "commands", "shown_sender", "sender_origin",
                           "reference", "recipient_identity", "silence_policy", "producer_release", "director_release",
                           "acceptance", "owner_generation", "delivery_id", "kept_batch_text", "socket_reply",
                           "kept_entry", "kept_handoff", "receipt_deadline", "failure_log"}}
    recipient_key = optional_str(attr(args, "recipient_key"))
    options = Options(selection=selection, sender=optional_str(get["sender"]), summary=optional_str(get["summary"]),
                      key=optional_str(get["key"]), repeat_minutes=optional_float(get["repeat_minutes"]),
                      scope=scope, timeout=optional_float(get["timeout"]) or delivery_timeout(),
                      need=cast(Need, get["need"]), action=action, text=optional_str(get["text"]),
                      file=optional_str(get["file"]), answerable=get["answerable"] is True, text_id=text_id, values=tuple(raw_values),
                      commands=tuple(commands), clears_when=optional_str(get["clears_when"]) or "",
                      self_clearing=get["self_clearing"] is True,
                      human=get["human"] is True, no_accounting=get["no_accounting"] is True,
                      broadcast_notice=as_str(get["broadcast_notice"]),
                      report_recipient=get["report_recipient"] is True,
                      shown_sender=ShownSender(forwarded_sender) if forwarded_sender is not None else SenderNotResolved(),
                      sender_origin=origin, due=due, reference=reference,
                      silence_policy=(silence.SilencePolicy.SEND_THROUGH_SILENCE if attr(args, "through_silence") is True
                                      else silence.SilencePolicy.KEEP_DURING_SILENCE),
                      recipient_identity=LogicalRecipientIdentity(recipient_key) if recipient_key else TransportRecipientIdentity(),
                      review_delivery=get["review_delivery"] is True, retry_words=get["retry_words"] is True,
                      urgent=get["urgent"] is True,
                      skip_closed=get["skip_closed"] is True, user_asked=get["user_asked"] is True,
                      once_per_key=get["once_per_key"] is True, review_ask=optional_str(get["review_ask"]) or "",
                      message_kind=cast(review_hold.SessionMessageKind, get["message_kind"]),
                      owner_generation=cast(int, attr(args, "owner_generation")),
                      result_context=cast(DeliveryContext, get["result_context"]),
                      forwarded_kept=get["forwarded_kept"] is True, peer_receipt=as_str(get["peer_receipt"]),
                      prior_copies=cast(int, get["prior_copies"]),
                      delivery_id=as_str(attr(args, "delivery_id")), broadcast_retry=get["broadcast_retry"] is True)
    if options.skip_closed and (not to.startswith("codex:") or not isinstance(selection, RosterLookup)):
        parser.error("--skip-closed needs a codex: thread address")
    if options.to == USER and options.summary is None:
        parser.error("--to user needs --summary, its title, and takes no --codex")
    if options.to != USER and options.need != "note":
        parser.error("--need goes with --to user")
    if options.to == USER and options.need != "note" and not isinstance(options.action, ActionRequired):
        parser.error(f"--need {options.need} requires --action. {FIX}")
    if isinstance(options.recipient_identity, LogicalRecipientIdentity) and options.key is None:
        parser.error("--recipient-key needs --key")
    if options.review_delivery and (options.key is None or to == USER):
        parser.error("--review-delivery requires a keyed session send")
    if options.repeat_minutes is not None and options.key is None:
        parser.error("--repeat-minutes needs --key")
    if options.once_per_key and (to == USER or not options.key or options.urgent):
        parser.error("--once-per-key requires a keyed session send without --urgent")
    if get["clears_when"] is not None and not options.clears_when.strip():
        parser.error("--clears-when needs a command")
    if (options.clears_when or options.self_clearing) and (options.to != USER or options.need != "blocked"):
        parser.error("--clears-when and --self-clearing go with --to user --need blocked")
    return options


class RetireRequest(NamedTuple):
    to: str
    identity: PushIdentity


def parse_retire(argv: list[str]) -> RetireRequest:
    parser = argparse.ArgumentParser(prog="send.py retire")
    _ = parser.add_argument("--to", required=True)
    _ = parser.add_argument("--from", dest="sender", required=True)
    _ = parser.add_argument("--key", required=True)
    _ = parser.add_argument("--exact-tag-key", action="store_true", help=argparse.SUPPRESS)
    _ = parser.add_argument("--reference", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    to = as_str(attr(args, "to"))
    encoded = optional_str(attr(args, "reference"))
    if (encoded or attr(args, "exact_tag_key") is True) and to != USER:
        parser.error("push retirement options require --to user")
    try:
        reference = push_reference.read_reference(cast(object, json.loads(encoded)) if encoded else None)
    except ValueError as error:
        parser.error(str(error))
    return RetireRequest(
        to,
        PushIdentity(as_str(attr(args, "sender")), as_str(attr(args, "key")), reference),
    )


def usage_error(text: str) -> NoReturn:
    print(f"send.py: {text}", file=sys.stderr)
    sys.exit(2)


def body_text(options: Options) -> str:
    if options.text is not None:
        return options.text
    if options.file is not None:
        try:
            return Path(options.file).read_text(encoding="utf-8")
        except OSError as error:
            usage_error(f"cannot read --file: {error}")
    if sys.stdin.isatty():
        usage_error("give the message with --text, --file or stdin")
    return sys.stdin.read()


def sender_shown_name(sender: str, stamp: SenderStamp, observed: roster.Roster) -> str:
    """Resolve the display from the native id without changing reply addresses."""
    from scripts.message import roster

    if isinstance(stamp, UnavailableSender):
        return sender
    matches = _native_address_matches(sender_native_id(stamp), observed.entries)
    if len(matches) == 1:
        return roster.shown_name(matches[0]).render()
    return sender


def sender_stamp() -> SenderStamp:
    """Read the native sender identity independently of the display name."""
    from scripts.message import roster

    identity = roster.sender_identity(os.environ)
    if isinstance(identity, roster.ClaudeSession):
        return ClaudeSender(identity.session_id)
    if isinstance(identity, roster.CodexThread):
        return CodexSender(identity.thread_id)
    return UnavailableSender()


def sender_native_id(stamp: SenderStamp) -> str:
    if isinstance(stamp, ClaudeSender):
        return f"session:{stamp.session_id}"
    if isinstance(stamp, CodexSender):
        return f"codex:{stamp.thread_id}"
    return "unavailable"


def read_sender_stamp(value: object) -> SenderStamp:
    """Decode recorded provenance without reading the current runtime."""
    if value == "unavailable":
        return UnavailableSender()
    if isinstance(value, str):
        kind, separator, identity = value.partition(":")
        if separator and re.fullmatch(r"[\w-]+", identity):
            if kind == "session":
                return ClaudeSender(identity)
            if kind == "codex":
                return CodexSender(identity)
    raise ValueError("invalid sender native id")


def shown_sender_line(sender: str, display: str) -> str:
    return f"\nShown sender: {display}" if display != sender else ""


def queued_sent_line(stored_time: str) -> str:
    try:
        at = datetime.fromisoformat(stored_time)
        return sent_line(at) if at.utcoffset() is not None else ""
    except (OverflowError, ValueError):
        return ""


def stamped_text(first: str, rest: str, stamp: SenderStamp, *, batch_text: bool = False) -> str:
    preview, separator, remainder = quote_sender_lines(first).partition("\n")
    return (preview + f"\nSender native id: {sender_native_id(stamp)}" + separator + remainder
            + (rest if batch_text else quote_sender_lines(rest)))


def delivery_preview(text: str, *, urgent: bool) -> str:
    if urgent and not text.startswith(review_hold.URGENT_PREFIX):
        return f"{review_hold.URGENT_PREFIX} {text}"
    return text


def relay_batch_receipt_text(claim: DirectRelayClaim) -> str:
    return f"Batch receipt: {claim.entry_id}"


def agent_text(message: Message, *, via_relay: bool = False) -> str:
    """Format caller text and add the sending machine's display and native stamp."""
    batch_text = message.has_batch_text
    text = message.text if batch_text else quote_sender_lines(message.text)
    first, separator, rest = text.partition("\n")
    sender = relay_session_name(message.sender) if via_relay else message.sender
    preview = delivery_preview(first, urgent=message.urgent)
    recovered_group = message.kept_batch_text and text.endswith(f"Batch receipt: {message.delivery_id}")
    tag = f" · Delivery ID: {message.delivery_id}" if via_relay and message.delivery_id and not recovered_group else ""
    body = stamped_text(preview + shown_sender_line(sender, message.shown_sender) + message.sent_header + tag,
                        separator + rest, message.stamp, batch_text=batch_text)
    claim = message.direct_relay_claim
    if (via_relay and isinstance(claim, DirectRelayClaim)
            and (message.review_batch or claim.key.startswith(DIRECTOR_FALLBACK_PREFIX))):
        return f"{body}\n\n{relay_batch_receipt_text(claim)}"
    return body


def delivered_text(message: Message, entry_id: str) -> str:
    name = MESSAGE_LINE_BREAK.sub(" ", message.sender.removeprefix(DEFAULT_SENDER))
    summary = MESSAGE_LINE_BREAK.sub(" ", message.summary)
    shown = shown_sender_line(message.sender, message.shown_sender)
    if shown:
        shown = "\n" + MESSAGE_LINE_BREAK.sub(" ", shown.removeprefix("\n"))
    preview = delivery_preview(f"{name}: {summary}", urgent=message.urgent)
    return stamped_text(f"{preview}{shown}{message.sent_header}\nTag: {entry_id[:8]}",
                        "\n\n" + message.text, message.stamp, batch_text=message.has_batch_text)


# The GitHub keys cold and Refused or needs go rows on the Alerts page (scripts/alerts/registry.py).
KEYS_COLD_ALERT = 34
REFUSED_ALERT = 41
SWITCHED_TEXTS = {"github.keys_cold": KEYS_COLD_ALERT, NEEDS_GO_TEXT: REFUSED_ALERT,
                  **registry.NIXOS_ALERT_NUMBERS}


def switched_off(options: Options) -> Result | None:
    """The skip of a user push whose alert the Alerts page switched off, else None."""
    number = SWITCHED_TEXTS.get(options.text_id) if options.to == USER else None
    if number is None or switch.allowed(number):
        return None
    return Result("skipped", f"the Alerts page switched alert {number} off")


def settle_peer_copy(receipt: str, outcome: Literal["accepted", "limit"] | PeerAcceptance) -> None:
    """Keep recent replies for SSH retries. Only live messages need individual counters."""
    capacity = conf.read("send_repeat_guard").whole("max_keys")
    with key_states(require_readable=True) as states:
        _ = states.pop("peer-copy:" + receipt, None)
        recent = states.setdefault("peer-results", {"last": {}}).setdefault("peer_results", {})
        recent[receipt] = outcome
        while len(recent) > capacity:
            del recent[next(iter(recent))]


def result_handoff_key(key: str) -> str:
    """Keep the source ID across attempts and peer transfers."""
    return RESULT_HANDOFF + key.removeprefix(RESULT_HANDOFF).partition(":")[0]


def result_peer_key(target: str, key: str, text: str) -> str:
    if key.startswith(RESULT_HANDOFF):
        key = result_handoff_key(key)
    return "run-result-v1:" + text_hash(json.dumps([target, key, text]))


def peer_result_proof(target: str, receipt: str, body: str) -> str:
    return text_hash(json.dumps([target, receipt, body]))


def director_accepted(result: Result) -> bool:
    return result.outcome == "sent" or (
        result.outcome == "kept" and isinstance(result, (PauseHandoff, BatchHandoff)))


def submit_peer_result(options: Options, key: str) -> Result:
    target = options.to
    try:
        context = read_result_context(options.result_context)
        if context["role"] == "source" and (context["after_stop"] or
                (options.key or "").startswith(("kept-handoff:", "director-attempt:"))):
            return Result("retry", "The director needs a handoff.")
    except ValueError as error:
        return Result("retry", str(error))
    body = body_text(options)
    proof = peer_result_proof(target, options.peer_receipt, body)
    handoff = context["role"] == "handoff"
    copy = HandoffCopy.ABSENT
    if handoff:
        original = options.key or ""
        base = result_handoff_key(original) if original.startswith(RESULT_HANDOFF) else "director-attempt"
        attempt = base + ":peer:" + proof
        # The queue writes its proof before removal. Read the proof after the queue.
        if queued_director_copy(target, base if base.startswith(RESULT_HANDOFF) else attempt):
            return Result("retry", "The director queue owns this result.")
    else:
        attempt = "director-attempt:" + uuid.uuid4().hex
    records = read_key_states(require_readable=True)
    state = records.get(key, {"last": {}})
    confirmed = state.get("director_proof") == proof or handoff and handoff_arrived(
        records.get(attempt, {"last": {}}), target, attempt, body)
    if handoff and not confirmed:
        copy = recover_result_handoff(target, body, attempt, context)
    if confirmed:
        result = Result("sent", "The peer confirmed this result.")
    elif copy is HandoffCopy.ARRIVED:
        result = Result("sent", "The peer transcript confirms this result.")
    elif copy is HandoffCopy.UNPROVED:
        result = Result("retry", POSTMASTER_UNCONFIRMED)
    elif copy is HandoffCopy.EXPIRED:
        result = Result("retry", DIRECTOR_COPY_UNKNOWN)
    else:
        # The worker queue on the sender owns the source.
        policy = context if handoff else OrdinaryMessage.ORDINARY
        result = send(options._replace(peer_receipt="", text=body, key=attempt, delivery_id=attempt,
                                       prior_copies=0, result_context=policy, kept_handoff=handoff))
    if director_accepted(result) and state.get("director_proof") != proof:
        with key_states(require_readable=True) as states:
            states.setdefault(key, {"last": {}})["director_proof"] = proof
    if options.report_recipient and director_accepted(result):
        print("RESULT_RECEIVED " + proof, file=sys.stderr)
    return result


def submit_peer_copy(options: Options) -> Result:
    """Keep the count on the submitting host even when SSH loses the reply."""
    key = "peer-copy:" + options.peer_receipt
    target = options.to
    with delivery_turn(Message(target, "", "", "", key)) as acquired:
        if not acquired:
            return Result("retry", "another submission owns the peer receipt")
        if options.peer_receipt.startswith("run-result-v1:"):
            return submit_peer_result(options, key)
        records = read_key_states(require_readable=True)
        state = records.get(key, {"last": {}})
        previous = records.get("peer-results", {"last": {}}).get("peer_results", {}).get(options.peer_receipt)
        if state.get("once_accepted"):
            settle_peer_copy(options.peer_receipt, "accepted")
            return Result("skipped", ONCE_ACCEPTED)
        if isinstance(previous, dict):
            return Result("skipped", ONCE_ACCEPTED, arrival=codex_daemon.decode_arrival(previous["arrival"]))
        if previous == "accepted":
            return Result("skipped", ONCE_ACCEPTED)
        if previous == "limit":
            return DeliveryLimitReached("retry", "the peer submitted the last permitted copy")
        copies = max(options.prior_copies, state.get("delivery_copies", {}).get(target, 0))
        # An unkeyed retry uses its local delivery ID as a temporary key.
        once = options.once_per_key and not options.director_release and (
            not options.forwarded_kept or options.key != options.delivery_id)
        limit = 1 if once or (options.key or "").startswith("kept-handoff:") else delivery_copy_limit()
        if copies >= limit:
            settle_peer_copy(options.peer_receipt, "limit")
            return DeliveryLimitReached("retry", "the peer submitted the last permitted copy")
        result = send(options._replace(peer_receipt=""))
        accepted = result.outcome in ("sent", "queued", "kept") or (
            result.outcome == "skipped" and is_once_accepted_skip(result.detail))
        submitted = result.outcome == "sent" or isinstance(result, (UncertainRelayDelivery, WorkerMessageUnconfirmed))
        if accepted:
            settle_peer_copy(options.peer_receipt, PeerAcceptance(arrival=codex_daemon.encode_arrival(result.arrival)))
        elif submitted:
            if copies + 1 >= limit:
                settle_peer_copy(options.peer_receipt, "limit")
                if not options.forwarded_kept and not options.review_delivery:
                    return result
                return DeliveryLimitReached("retry", "the peer submitted the last permitted copy")
            with key_states(require_readable=True) as states:
                saved = states.setdefault(key, {"last": {}})
                saved.setdefault("delivery_copies", {})[target] = copies + 1
        return result


def report_damaged_keys() -> None:
    """Tell the reader of the message notices which key changes a writer could not read."""
    for directory in (STATE, STATE / "notice-recovery"):
        path = directory / review_hold.DAMAGED_KEYS
        if not path.exists():
            continue
        try:
            receipt = text_hash(path.read_bytes().hex())
            saved = path.with_name(f"{path.name}.{receipt}")
            _ = save_failed_message("message keys", "send.py",
                                    f"Send could not read some message key changes and moved them to {saved}. "
                                    + "A message with one of these keys can arrive twice or not at all.",
                                    "Check the damaged message keys.", receipt, print_archive=False)
            _ = review_hold.request_kept_delivery(PENDING_READER)
            _ = path.rename(saved)
        except (*review_hold.BATCH_READ_ERRORS, staff.StaffRefused) as error:
            # The next send tries again. The receipt permits one notice.
            repeat_guard.warn(f"damaged message keys: {path}: {error}")


def send(options: Options) -> Result:
    review_hold.prepare_message_keys(STATE, now())
    report_damaged_keys()
    if options.kept_entry is None and (any((STATE / "unresolved-replies").glob("*.jsonl"))
                                       or any((STATE / "socket-reply-queues").glob("*.jsonl"))):
        review_hold.start_reply_timer_check()
    if options.peer_receipt:
        return submit_peer_copy(options)
    if options.text_id == AUTO_MODE_TEXT:
        return record_refusal(options)
    if (off := switched_off(options)) is not None:
        return off
    once = options.key if options.once_per_key else None
    if once is not None:
        identity = Message("once", "", "", "", once, sent_header="")
        with delivery_turn(identity, once=True) as acquired:
            if not acquired:
                reason = f"key {once!r} has a delivery in progress"
                return DirectorBatchLockBusy("retry", reason) if options.director_release else Result("retry", reason)
            result = send_once(options, once)
            files = review_hold.PauseFiles.for_key(once)
            if (options.message_kind is not review_hold.SessionMessageKind.USER_ANNOUNCEMENT
                    and files is not None and once == files.continuation_key
                    and options.sender == "shutdown" and options.summary == "agents lifecycle"
                    and (result.outcome == "sent" or result.outcome == "skipped" and result.detail == ONCE_ACCEPTED)):
                return finish_pause_delivery(options, files, result)
            return result
    return send_with_membership(options)


def finish_pause_delivery(options: Options, files: review_hold.PauseFiles, result: Result) -> Result:
    try:
        with review_hold.pause_lock(files.identity):
            if files.sealed_path.exists() and not review_hold.continuation_accepted(files.followup_key, STATE):
                review_hold.complete_pause_transfers(files, files.followup_key, now().timestamp(), STATE)
        if current_pause_followup_pending(files):
            notice = send(options._replace(key=files.followup_key, text=review_hold.PAUSE_FOLLOWUP_NOTICE.rstrip(),
                                           scope=LocalOnly()))
            if notice.outcome != "sent" and not (notice.outcome == "skipped" and notice.detail == ONCE_ACCEPTED):
                return Result("pending", f"pause follow-up: {notice.detail}")
        with review_hold.pause_lock(files.identity):
            if files.sealed_path.exists():
                at = now().timestamp()
                review_hold.record_resumed_producer_batches(review_hold.BatchRecipientKey(str(files.identity)), at, STATE)
                legacy, _ = review_hold.legacy_pause_transfers(files)
                for key in legacy:
                    try:
                        with review_hold.read_and_format_review(key.state_path):
                            review_hold.record_resumed_producer_batches(key, at, STATE, schedule=False, pause=files)
                    except review_hold.ReviewFileError as error:
                        review_hold.report_review_error(error)
                review_hold.finish_director_pause_transfers(files, at, STATE)
    except (OSError, ValueError) as error:
        return Result("pending", f"pause follow-up: {error}")
    return result


@contextmanager
def director_completion_deadline() -> Generator[None]:
    """Suspend the deadline on this thread while the current group settles."""
    operation = worker_lifecycle._operation  # pyright: ignore[reportPrivateUsage]
    previous = operation.deadline
    operation.deadline = math.inf
    try:
        yield
    finally:
        operation.deadline = previous


def director_attempt_receipt(key: str, session: str, address: str, attempt: PendingDelivery,
                             entry_id: str) -> RelayTranscriptReceipt:
    saved = attempt.get("postmaster")
    if saved and saved["stage"] == "relay-unconfirmed" and saved["entry_id"] == entry_id and "transcript_receipt" in saved:
        receipt = saved["transcript_receipt"].copy()
        receipt["sent_at"] = attempt["started"]
        return receipt
    target = attempt.get("recipient")
    conversation = address.removeprefix(SESSION_PREFIX) if address.startswith(SESSION_PREFIX) else session
    if target is not None and target["kind"] != "relay-process":
        conversation = target["conversation"]
    claim = DirectRelayClaim(key, address, entry_id)
    return RelayTranscriptReceipt(session=conversation, text=relay_batch_receipt_text(claim), sent_at=attempt["started"])


def save_director_retry(state: KeyState, key: str, session: str, address: str, attempt: PendingDelivery,
                        entry_id: str, *, submitted: bool = True) -> None:
    # Allow one immediate retry. Keep the receipts of submitted copies across transport failures.
    previous = state.get("director_retry")
    retry_at = 0.0
    earlier: list[RelayTranscriptReceipt] = []
    if previous:
        retry_at = datetime.fromisoformat(attempt["started"]).timestamp() + review_hold.batch_retry_seconds()
        earlier = previous.get("earlier", [])
        if previous.get("submitted", True):
            earlier = [previous["receipt"], *earlier]
    state["director_retry"] = DirectorRetry(
        receipt=director_attempt_receipt(key, session, address, attempt, entry_id), retry_at=retry_at,
        submitted=submitted, earlier=earlier)


def confirm_director_copy(key: str, retry: DirectorRetry) -> bool:
    receipts = [retry["receipt"], *retry.get("earlier", [])]
    deadline = shared_deadline(time.monotonic() + delivery_timeout(), 2)
    for index, receipt in enumerate(receipts):
        with operation_deadline.within(shared_deadline(deadline, len(receipts) - index)):
            found = director_relay_transcript_received(receipt)
        if found is True:
            record_once(key)
            record_batch_confirmation(key, receipt)
            return True
    return False


def shared_deadline(deadline: float, remaining: int) -> float:
    """Reserve equal time for each remaining check."""
    end = worker_lifecycle.effective_deadline(deadline)
    if remaining <= 1 or end == math.inf:
        return end
    start = time.monotonic()
    return start + (end - start) / remaining


def record_batch_confirmation(key: str, receipt: RelayTranscriptReceipt) -> None:
    if key.startswith("producer-batch:") and receipt["text"].startswith("Batch receipt: "):
        review_hold.batch_event(STATE, key, "relay", receipt["session"],
                                entry_id=receipt["text"].removeprefix("Batch receipt: "))


def scan_transcripts(receipts: list[RelayTranscriptReceipt], deadline: float, *, producer: bool,
                     key: str = "") -> bool | None:
    """One match proves delivery. Only complete misses prove absence."""
    complete = True
    for index, receipt in enumerate(receipts):
        with operation_deadline.within(shared_deadline(deadline, len(receipts) - index)):
            found = relay_transcript_received(receipt, producer=producer)
        if found:
            record_batch_confirmation(key, receipt)
            return True
        if found is None:
            complete = False
    return False if complete else None


def once_relay_status(key: str, *, producer: bool = False, require_readable: bool = False, receipt_query: bool = False,
                      director_batch: bool = False, receipt_deadline: float = math.inf,
                      director: tuple[str, staff.StaffId | review_hold.NoDirectorBatchOwner, KeyState] | None = None,
                      director_kind: staff.Kind | None = None,
                      completion: ExitStack | None = None) -> ClaimGranted | RepeatAccepted | RepeatPending:
    files = review_hold.PauseFiles.for_key(key)
    if files is not None and key == files.continuation_key and recover_pause_relay(files):
        return RepeatAccepted(ONCE_ACCEPTED)
    scanned: dict[str, tuple[PendingDelivery, bool | Exception]] = {}
    retry_misses: dict[str, PendingDelivery] = {}
    scan_timeout: float | None = None
    scan_deadline = math.inf

    if director is None:
        snapshot = read_key_states(require_readable=require_readable).get(key, {"last": {}})
        pending = pending_deliveries(snapshot)
        if producer and not pending and "producer_receipts" in snapshot:
            saved = snapshot["producer_receipts"]
            found = scan_transcripts(saved, receipt_deadline, producer=producer, key=key)
            if found:
                record_once(key)
                return RepeatAccepted(ONCE_ACCEPTED)
            if found is None:
                return ProducerScanIncomplete(POSTMASTER_UNCONFIRMED)
            if len(saved) >= delivery_copy_limit():
                return ProducerCopyLimit(POSTMASTER_UNCONFIRMED)
        incomplete = False
        for address, attempt in pending.items():
            claim = attempt.get("postmaster")
            if claim is None or claim["stage"] != "relay-unconfirmed":
                continue
            receipt = claim.get("transcript_receipt")
            if receipt and (_owner_released(claim) or producer and _owns_attempt(claim)
                            or key.startswith(DIRECTOR_FALLBACK_PREFIX)):
                found = scan_transcripts([receipt, *snapshot.get("producer_receipts", [])],
                                         receipt_deadline, producer=producer, key=key)
                if found:
                    scanned[address] = (attempt, True)
                elif producer and found is None:
                    incomplete = True
                elif producer:
                    scanned[address] = (attempt, False)
                    if "body_sha256" not in receipt:
                        retry_misses[address] = attempt
        if incomplete and not any(match is True for _, match in scanned.values()):
            return ProducerScanIncomplete(POSTMASTER_UNCONFIRMED)
    elif not director[2].get("director_relay_expired"):
        session, _, director_state = director
        pending = pending_deliveries(director_state)
        for address, attempt in pending.items():
            claim = attempt.get("postmaster")
            if not attempt.get("once_per_key") or claim is None:
                continue
            scan_started = time.monotonic()
            seconds_left = director_relay_seconds_left(attempt)
            at_limit = seconds_left <= 0
            receipt = None
            if at_limit or (claim["stage"] == "relay-unconfirmed" and "transcript_receipt" in claim):
                receipt = director_attempt_receipt(key, session, address, attempt, claim["entry_id"])
            if at_limit or (claim["stage"] == "relay-unconfirmed" and _owner_released(claim)):
                caller_deadline = worker_lifecycle.effective_deadline()
                if at_limit and scan_timeout is None:
                    scan_timeout = delivery_timeout()
                    scan_deadline = time.monotonic() + scan_timeout
                own_deadline = scan_deadline if at_limit else scan_started + seconds_left
                with operation_deadline.within(own_deadline):
                    result = director_relay_transcript_received(receipt) if receipt is not None else None
                    if (not at_limit and receipt is not None and (result is False or result is DirectorScanIncomplete.MISS)
                            and relay_transcript_received(receipt)):
                        result = True
                if result is False:
                    retry_misses[address] = attempt
                seconds_left = director_relay_seconds_left(attempt)
                if scan_timeout is None and seconds_left <= 0:
                    scan_timeout = delivery_timeout()
                    scan_deadline = time.monotonic() + scan_timeout
                if (isinstance(result, Exception) and caller_deadline >= own_deadline
                        and scan_timeout is not None and seconds_left <= -scan_timeout):
                    result = False
                scanned[address] = (attempt, False if result is None or result is DirectorScanIncomplete.MISS else result)
        if scan_timeout is not None and retry_misses and not any(result is True for _, result in scanned.values()):
            # Scan younger claims using the same budget. These scans can only supply retry proof.
            with operation_deadline.within(scan_deadline):
                for address, attempt in pending.items():
                    if address in scanned or attempt.get("once_per_key") is not True or "postmaster" not in attempt:
                        continue
                    try:
                        receipt = director_attempt_receipt(key, session, address, attempt, attempt["postmaster"]["entry_id"])
                        if director_relay_transcript_received(receipt) is False:
                            retry_misses[address] = attempt
                    except (OSError, ValueError, KeyError, TypeError, RecursionError):
                        break
    with ExitStack() as check_scope:
        scope = completion if completion is not None else check_scope
        settling = scan_timeout is not None or any(result is True for _, result in scanned.values())
        if settling:
            _ = scope.enter_context(director_completion_deadline())
        revalidate = not settling and any(isinstance(result, Exception) for _, result in scanned.values())
        with director_completion_deadline() if revalidate else nullcontext():
            status = check_once_relay_status(key, scanned, require_readable=require_readable,
                                            director_batch=director_batch, director=director,
                                            receipt_query=receipt_query,
                                            retry_misses=retry_misses, director_kind=director_kind)
        if isinstance(status, DirectorRelayLimitReached) and not settling:
            _ = scope.enter_context(director_completion_deadline())
        return status


def release_stopped_director_claims(key: str, state: KeyState, pending: dict[str, PendingDelivery],
                                    session: str, owner: staff.StaffId | review_hold.NoDirectorBatchOwner,
                                    director_kind: staff.Kind | None, membership: staff.StaffSnapshot | None) -> bool:
    """Release the group's claims under the keys lock if every attempt can retry."""
    if isinstance(owner, review_hold.NoDirectorBatchOwner) or any(
            field in state for field in ("once_accepted", "once_confirmed", "once_remote", "once_delivery_interrupted",
                                         "director_relay_expired", "codex_batch_queue", "legacy_worker_pane",
                                         "acknowledged", "clearing", "clearings", "user_question")):
        return False
    try:
        submission = as_dict(state.get("batch_submission"))
        prepared_id = as_str(submission.get("entry_id"))
        prepared = submission == {"stage": "prepared"} or (
            submission == {"stage": "prepared", "entry_id": prepared_id}
            and re.fullmatch(r"[a-f0-9]{32}", prepared_id) is not None)
        if ("batch_submission" in state and not prepared) or not isinstance(as_dict(state).get("last"), dict):
            return False
        if any(datetime.fromisoformat(mark).utcoffset() is None for mark in state["last"].values()):
            return False
        if membership is None:
            return False
        row = membership.by_id(owner)
        original = membership.by_current_session(session)
        if (row is None or base_kind(row.kind) != director_kind
                or row.awaits_legacy_removal or (original is not None and original.id != owner)):
            return False
        current = str(row.current_session)
        retry_paths = {queue_for(f"session:{current}")}
        darwin = process_start.process_start_format() == "darwin-lstart-utc-c-v1"
        max_pid = 99_999 if darwin else 4_194_303
        for address, attempt in pending.items():
            saved = as_dict(attempt)
            limit = saved.get("limit_seconds")
            if (not isinstance(limit, (int, float)) or isinstance(limit, bool) or not 0 < limit < math.inf
                    or any(field in saved for field in ("codex_pane_unconfirmed", "codex_pane_expires_at",
                                                       "codex_pane_logical_recipient", "owner_pid",
                                                       "owner_start", "clearing"))):
                return False
            _ = director_relay_seconds_left(attempt)
            if ("accepted_before" in saved
                    and datetime.fromisoformat(as_str(saved["accepted_before"])).utcoffset() is None):
                return False
            if saved.get("once_per_key") is not True:
                return False
            native = address.startswith(SESSION_PREFIX)
            conversation = address.removeprefix(SESSION_PREFIX) if native else session
            if not conversation or (not native and address != staff_queue_key(owner)):
                return False
            retry_paths.add(queue_for(f"session:{conversation}"))
            if "recipient" in saved:
                target = as_dict(saved["recipient"])
                if not _valid_queued_mailbox(target) or target.get("machine") != machine():
                    return False
                if native:
                    if (target["kind"] != "conversation" or target["conversation"] != conversation
                            or "staff_id" in target):
                        return False
                elif (target["kind"] != "staff" or target.get("staff_id") != owner
                      or target["conversation"] not in (session, current)):
                    return False
                generation = as_dict(target.get("generation"))
                if "generation" in target and (cast(int, generation["pid"]) > max_pid
                                               or not as_str(generation.get("started")).strip()):
                    return False
            claim = as_dict(saved.get("postmaster"))
            pid = claim.get("owner_pid")
            start = as_str(claim.get("owner_start"))
            if (re.fullmatch(r"[a-f0-9]{32}", as_str(claim.get("entry_id"))) is None
                    or not isinstance(pid, int) or isinstance(pid, bool) or not 0 < pid <= max_pid
                    or "transcript_receipt" in claim):
                return False
            if darwin:
                if re.fullmatch(r"[A-Z][a-z]{2} [A-Z][a-z]{2} (?: [1-9]|[12][0-9]|3[01]) "
                                + r"[0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]{4}", start) is None:
                    return False
                weekday, month, day, clock, year = start.split()
                months: dict[str, int] = {"Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
                                          "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12}
                month_number = months[month]
                started = datetime.fromisoformat(f"{year}-{month_number:02d}-{int(day):02d}T{clock}")
                if weekday != "Mon Tue Wed Thu Fri Sat Sun".split()[started.weekday()]:
                    return False
            elif re.fullmatch(r"0|[1-9][0-9]{0,19}", start) is None or int(start) >= 2**64:
                return False
            stage = as_str(claim.get("stage"))
            if not (stage == "direct-relay-ready"
                    or (stage == "relay-unconfirmed" and prepared_id == claim["entry_id"])
                    or (stage == "resolved" and as_str(claim.get("outcome")) in ("failed", "withdrawn"))):
                return False
            if stage != "resolved" and "outcome" in claim:
                return False
            if not _owner_released(claim):
                return False
        with suppress(FileNotFoundError):
            retry_paths.update(path for path in (STATE / "queue").iterdir() if path.match("*.jsonl"))
        if director_batch_queues(session, owner, key, retry_paths=retry_paths):
            return False
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError, staff.StaffRefused):
        return False
    for address, attempt in pending.items():
        release_postmaster_claim(state, address, attempt)
    return True


def check_once_relay_status(key: str, scanned: dict[str, tuple[PendingDelivery, bool | Exception]], *,
                           require_readable: bool, director_batch: bool,
                           director: tuple[str, staff.StaffId | review_hold.NoDirectorBatchOwner, KeyState] | None,
                           receipt_query: bool,
                           retry_misses: dict[str, PendingDelivery], director_kind: staff.Kind | None,
                           ) -> ClaimGranted | RepeatAccepted | RepeatPending:
    status: ClaimGranted | RepeatPending = ClaimGranted()
    membership = None
    if director is not None and retry_misses:
        with suppress(OSError, ValueError, staff.StaffRefused):
            membership = staff.authority_snapshot()
    with key_states(require_readable=require_readable) as states:
        state = states.get(key, {"last": {}})
        if director:
            if state.get("once_accepted") or state.get("once_confirmed"):
                return RepeatAccepted(ONCE_ACCEPTED)
            # Older releases could stop between marking expiry and settling the batch.
            if state.pop("director_relay_expired", None):
                for address, attempt in pending_deliveries(state).items():
                    saved = attempt.get("postmaster")
                    if saved and saved["stage"] == "resolved" and saved["outcome"] == "expired":
                        release_postmaster_claim(state, address, attempt)
                _ = state.pop("batch_submission", None)
                return DirectorRelayLimitReached(DIRECTOR_RELAY_EXPIRED)
        elif director_group_receipt_blocked(key, states, receipt_query=receipt_query):
            return RepeatPending(POSTMASTER_UNCONFIRMED)
        pending = pending_deliveries(state)
        if director is None and retry_misses and retry_misses == pending:
            copies = len(state.get("producer_receipts", [])) + len(retry_misses)
            if not (state.get("once_accepted") or state.get("once_confirmed")):
                if copies >= delivery_copy_limit():
                    return ProducerCopyLimit(POSTMASTER_UNCONFIRMED)
                for address, attempt in retry_misses.items():
                    claim = attempt.get("postmaster")
                    assert claim is not None and claim["stage"] == "relay-unconfirmed" and "transcript_receipt" in claim
                    state.setdefault("producer_receipts", []).append(claim["transcript_receipt"])
                    release_postmaster_claim(state, address, attempt)
                _ = state.pop("batch_submission", None)
                return ClaimGranted()
        current_scans = {address: result for address, (attempt, result) in scanned.items()
                         if pending.get(address) == attempt}
        due = {address for address, attempt in pending.items() if director and attempt.get("once_per_key")
               and "postmaster" in attempt and director_relay_limit_reached(attempt)}
        due_scans = {address for address in due if isinstance(current_scans.get(address), bool)}
        early_error = next((result for address, result in current_scans.items()
                            if address not in due and isinstance(result, Exception)), None)
        # Check matches, then due claims without a result, then completed scans of due claims.
        addresses = sorted(pending, key=lambda address: (current_scans.get(address) is not True,
                                                         address not in due,
                                                         address in due_scans)) if current_scans else pending
        for address in addresses:
            attempt = pending[address]
            if not attempt.get("once_per_key"):
                continue
            if attempt.get("codex_pane_unconfirmed"):
                if key.startswith("producer-batch:"):
                    return BatchSubmissionUnconfirmed(CODEX_PANE_UNCONFIRMED)
                return RepeatCodexPanePending(CODEX_PANE_UNCONFIRMED)
            scan = current_scans.get(address)
            if address in due and address not in due_scans:
                return RepeatPending(str(scan) if isinstance(scan, Exception) else POSTMASTER_UNCONFIRMED)
            if early_error is not None and scan is not True and address not in due_scans:
                return RepeatPending(str(early_error))
            receipt_found = None
            if scan is True or address in due_scans:
                receipt_found = scan is True
            if (director is not None and receipt_found is False
                    and all(retry_misses.get(target) == saved for target, saved in pending.items())
                    and release_stopped_director_claims(key, state, pending, director[0], director[1], director_kind, membership)):
                return ClaimGranted()
            if director is not None and receipt_found and "postmaster" in attempt:
                transport = director_attempt_receipt(key, director[0], address, attempt, attempt["postmaster"]["entry_id"])
                record_batch_confirmation(key, transport)
            if director is not None and receipt_found is False and "postmaster" in attempt:
                save_director_retry(state, key, director[0], address, attempt, attempt["postmaster"]["entry_id"])
            prior = postmaster_claim(states, key, address, director_batch=director_batch or director is not None,
                                     receipt_query=receipt_query,
                                     director_receipt_found=receipt_found)
            if isinstance(prior, (RepeatAccepted, RelayTriesExhausted, BatchSubmissionUnconfirmed, DirectorRelayLimitReached)):
                return prior
            if isinstance(prior, RepeatPending):
                status = prior
        batch = state.get("batch_submission")
        if batch is not None and batch["stage"] == "submitting":
            if _owner_released(batch):
                return BatchSubmissionUnconfirmed(BATCH_SUBMISSION_UNCONFIRMED)
            status = RepeatPending(BATCH_SUBMISSION_UNCONFIRMED)
        if batch is None and any(name in state for name in ("codex_batch_queue", "codex_batch_pane", "legacy_worker_pane")):
            return BatchSubmissionUnconfirmed(BATCH_SUBMISSION_UNCONFIRMED)
        if (director is None and pending and isinstance(status, RepeatPending)
                and all(current_scans.get(address) is False for address in pending)):
            return ProducerScanMiss(status.reason)
    return status


def codex_batch_queue_received(target: CodexBatchQueueTarget, *, timeout: float) -> codex_daemon.BatchReceipt:
    """Read the saved daemon, or the thread transcript when no daemon holds the thread."""
    if switched_input_key(target["message_id"]) in read_key_states():
        # A profile switch moved the group from this queue to the queue of the member.
        return codex_daemon.BatchReceipt.RECEIVED
    if "socket" in target:
        socket_path = Path(target["socket"])
    else:
        thread_id = target["thread"]
        reads = codex_daemon.read_daemons(os.environ, timeout=operation_deadline.remaining(timeout))
        operation_deadline.check()
        sockets = {read.owner.socket for read in reads
                   if isinstance(read.sessions, list) and any(row.thread_id == thread_id for row in read.sessions)}
        if len(sockets) > 1:
            return codex_daemon.BatchReceipt.UNKNOWN
        if not sockets:
            return codex_batch_pane_received(CodexBatchPaneTarget(thread=target["thread"], text=target["text"]), final=True)
        socket_path, = sockets
    receipt = codex_daemon.batch_received(socket_path, target["thread"], target["message_id"], target["text"],
                                          timeout=operation_deadline.remaining(timeout))
    if receipt is codex_daemon.BatchReceipt.STOPPED:
        # The daemon queue stopped with its daemon. Only a started turn remains, in the thread transcript.
        return codex_batch_pane_received(CodexBatchPaneTarget(thread=target["thread"], text=target["text"]), final=True)
    return receipt


def codex_thread_is_current(thread: str) -> bool:
    try:
        return staff.authority_snapshot().by_current_session(thread) is not None
    except (OSError, ValueError, staff.StaffRefused):
        return True


def codex_batch_pane_received(target: CodexBatchPaneTarget, *, final: bool = False) -> codex_daemon.BatchReceipt:
    """Find the complete marked input in the original Codex transcript.

    A live Codex pane can hold typed input that is not yet in its transcript.
    So a miss proves absence only when the transcript is final: its daemon stopped, or no staff row holds the thread.
    """
    from scripts.lib.transcripts import codex_transcript_homes
    from scripts.production import worker_admission

    thread = target["thread"]
    if re.fullmatch(r"[A-Za-z0-9_-]+", thread) is None:
        return codex_daemon.BatchReceipt.ABSENT
    unreadable = False
    for home in codex_transcript_homes():
        operation_deadline.check()
        try:
            source = worker_admission.codex_transcript_source(thread, home)
        except ValueError:
            continue
        except OSError:
            unreadable = True
            continue
        try:
            records = worker_admission.transcript_records(
                source, boundary=worker_admission.TranscriptRecordBoundary.COMPLETE_LINES)
            with closing(records):
                meta = next(records, None)
                if (not isinstance(meta, dict) or meta.get("type") != "session_meta"
                        or as_dict(meta.get("payload")).get("id") != thread):
                    continue
                expected = "user:\n" + target["text"]
                for entry in records:
                    operation_deadline.check()
                    if isinstance(entry, dict) and worker_admission.transcript_entry(entry, set()) == expected:
                        return codex_daemon.BatchReceipt.RECEIVED
        except (OSError, ValueError):
            unreadable = True
    if unreadable or not final and codex_thread_is_current(thread):
        return codex_daemon.BatchReceipt.UNKNOWN
    return codex_daemon.BatchReceipt.ABSENT


def codex_batch_received(state: KeyState, *, timeout: float, key: str = "") -> codex_daemon.BatchReceipt:
    """Any copy found settles the group. Any failed read keeps it pending. Only complete misses allow a new copy."""
    receipts: list[codex_daemon.BatchReceipt] = []
    pane = state.get("codex_batch_pane")
    queue = state.get("codex_batch_queue")
    if pane is not None:
        try:
            with operation_deadline.within(shared_deadline(math.inf, 2 if queue else 1)):
                receipts.append(codex_batch_pane_received(pane))
        except TimeoutError:
            receipts.append(codex_daemon.BatchReceipt.UNKNOWN)
    if queue is not None and codex_daemon.BatchReceipt.RECEIVED not in receipts:
        receipts.append(codex_batch_queue_received(queue, timeout=operation_deadline.remaining(timeout)))
    if codex_daemon.BatchReceipt.RECEIVED in receipts:
        if key and pane is not None and receipts[0] is codex_daemon.BatchReceipt.RECEIVED:
            review_hold.batch_event(STATE, key, "codex-pane", pane["thread"])
        elif key and queue is not None:
            review_hold.batch_event(STATE, key, "codex-queue", queue["thread"], entry_id=queue["message_id"])
        return codex_daemon.BatchReceipt.RECEIVED
    if codex_daemon.BatchReceipt.UNKNOWN in receipts:
        return codex_daemon.BatchReceipt.UNKNOWN
    return codex_daemon.BatchReceipt.ABSENT


def prepare_codex_batch_copy(key: str) -> None:
    """Clear the submission marker after complete misses, so the release sends the group again with the same ID."""
    with key_states(require_readable=True) as states:
        states[key]["batch_submission"] = PreparedBatchSubmission(stage="prepared")


def send_once(options: Options, key: str) -> Result:
    pause_notice = (options.sender == "shutdown" and options.summary == "agents lifecycle"
                    and review_hold.PauseFiles.for_key(key) is not None)
    if pause_notice or options.director_release:
        try:
            if review_hold.continuation_accepted(key, STATE):
                return Result("skipped", ONCE_ACCEPTED)
        except (OSError, ValueError) as error:
            return Result("pending", f"could not read the acceptance receipt: {error}")
    accepted = not (pause_notice or options.director_release) and recover_once(key)
    batch_release = not isinstance(options.producer_release, review_hold.NoReservedMessageBatch)
    if accepted:
        if batch_release:
            saved_state = read_key_states(require_readable=True).get(key, {"last": {}})
            return Result("skipped", ONCE_ACCEPTED, arrival=codex_daemon.decode_arrival(saved_state.get("arrival")))
        if _once_uses_staff_receipt(options):
            return _send_once_attempt(options, key)
        return Result("skipped", ONCE_ACCEPTED)
    states = read_key_states(require_readable=batch_release)
    if not options.director_release and director_group_receipt_blocked(key, states):
        return Result("pending", POSTMASTER_UNCONFIRMED)
    state = states.get(key, {"last": {}})
    pane = state.get("legacy_worker_pane")
    batch = state.get("batch_submission")
    has_codex_target = "codex_batch_queue" in state or "codex_batch_pane" in state
    # An old Codex pane saved only the submission marker. Claude saved a postmaster claim or worker target.
    codex_waiting = batch["stage"] == "submitting" if batch is not None else has_codex_target
    pending = pending_deliveries(state) if batch_release else {}
    transcripts = list(state.get("producer_receipts", []))
    for attempt in pending.values():
        claim = attempt.get("postmaster")
        if claim and claim["stage"] == "relay-unconfirmed" and "transcript_receipt" in claim:
            transcripts.append(claim["transcript_receipt"])
    check_pane = pane is not None and (batch is None or batch["stage"] == "submitting")
    destination = state.get("once_remote")
    remaining = len(transcripts) + int(destination is not None)
    incomplete: Result | None = None
    if batch_release and codex_waiting:
        try:
            with operation_deadline.within(shared_deadline(options.receipt_deadline, 1 + check_pane + remaining)):
                receipt = codex_batch_received(state, key=key, timeout=operation_deadline.remaining(options.timeout))
        except TimeoutError:
            receipt = codex_daemon.BatchReceipt.UNKNOWN
        if receipt is codex_daemon.BatchReceipt.RECEIVED:
            saved = state.get("codex_batch_queue")
            arrival = codex_daemon.decode_arrival(saved.get("arrival")) if saved else codex_daemon.ClientPresence.UNCHECKED
            record_once(key)
            return Result("skipped", ONCE_ACCEPTED, arrival=arrival)
        if receipt is codex_daemon.BatchReceipt.UNKNOWN:
            incomplete = CodexBatchPending("pending", BATCH_SUBMISSION_UNCONFIRMED)
        elif pane is None and not any(attempt.get("once_per_key") for attempt in pending.values()):
            # The daemon accepts duplicate IDs. Retry only after a complete miss.
            prepare_codex_batch_copy(key)
    if check_pane and pane is not None:
        try:
            with operation_deadline.within(shared_deadline(options.receipt_deadline, 1 + remaining)):
                operation_deadline.check()
                received = legacy_worker_prompt_received(key, pane)
        except TimeoutError:
            incomplete = incomplete or ProducerReceiptIncomplete("pending", BATCH_SUBMISSION_UNCONFIRMED)
        else:
            if received:
                record_once(key)
                return _send_once_attempt(options, key) if _once_uses_staff_receipt(options) else Result("skipped", ONCE_ACCEPTED)
    if destination is not None:
        with operation_deadline.within(shared_deadline(options.receipt_deadline, remaining)):
            remote_received = remote_once_receipt(destination, key)
        if remote_received:
            record_once(key)
            if state.get("once_remote_notified") and not options.no_accounting:
                confirmed = Message(destination["recipient"], options.sender or default_sender(),
                                    options.summary or "", options.text or "", key, stamp=origin_stamp(options.sender_origin))
                log(confirmed, Result("sent", f"{destination['host']} confirmed the receipt for {key}."), now(),
                    kept_event="delivered")
            return _send_once_attempt(options, key) if _once_uses_staff_receipt(options) else Result("skipped", ONCE_ACCEPTED)
        if state.get("once_remote_notified"):
            return Result("pending", ONCE_REMOTE_UNCONFIRMED)
    if incomplete is not None:
        # Check for proof without releasing claims or preparing a retry.
        if scan_transcripts(transcripts, options.receipt_deadline, producer=batch_release, key=key):
            record_once(key)
            return Result("skipped", ONCE_ACCEPTED)
        return incomplete
    prior = once_relay_status(key, producer=batch_release, receipt_deadline=options.receipt_deadline,
                              require_readable=pause_notice or bool(options.director_release))
    if isinstance(prior, RepeatAccepted):
        return _send_once_attempt(options, key) if _once_uses_staff_receipt(options) else Result("skipped", ONCE_ACCEPTED)
    if isinstance(prior, ProducerScanIncomplete):
        return ProducerReceiptIncomplete("pending", prior.reason)
    if isinstance(prior, ProducerCopyLimit):
        return ProducerCopiesExhausted("pending", prior.reason)
    if isinstance(prior, ProducerScanMiss):
        return ProducerRelayStalled("pending", prior.reason)
    if batch_release and isinstance(prior, RepeatPending) and (
            "producer_receipts" in state or any("postmaster" in attempt for attempt in pending_deliveries(state).values())):
        return ProducerRelayPending("pending", prior.reason)
    if isinstance(prior, BatchSubmissionUnconfirmed):
        return UncertainBatchDelivery("pending", prior.reason)
    if isinstance(prior, RepeatUnconfirmed) and not (pause_notice or batch_release or options.director_release
                                                     or options.kept_entry is not None):
        return _send_once_attempt(options, key)
    if isinstance(prior, RelayTriesExhausted):
        if options.kept_entry is not None:
            log_unrouted_kept(options, prior.reason)
            return Result("pending", "The next delivery can use a new receipt.")
        if pause_notice or batch_release or options.director_release:
            log_unrouted_kept(options, prior.reason)
            return Result("failed", prior.reason)
        return _send_once_attempt(options, key)
    if isinstance(prior, RepeatPending):
        return Result("pending", prior.reason)
    return _send_once_attempt(options, key)


def _once_uses_staff_receipt(options: Options) -> bool:
    if options.director_release or options.to == USER:
        return False
    if isinstance(options.selection, FixedStaffLookup) and isinstance(options.selection.owner, staff.StaffOwner):
        return is_test_kind(options.selection.owner.row.kind)
    if not (options.owner_generation or options.delivery_id):
        return False
    try:
        ownership = _staff_delivery_owner(options, staff.snapshot())
    except staff.StaffUnreadable:
        return False
    if isinstance(ownership, staff.OwnerFenced) and not is_test_kind(ownership.owner.row.kind):
        return False
    return isinstance(ownership, (staff.StaffOwner, staff.OwnerFenced, staff.OwnerStopped, staff.OwnerUnproved))


def _send_once_attempt(options: Options, key: str) -> Result:
    try:
        result = send_with_membership(options)
    except (RecipientNameMissing, RecipientNameAmbiguous) as error:
        return Result("refused", error.reason)
    except SystemExit as error:
        if error.code != 2:
            raise
        result = Result("failed", "the recipient could not be resolved")
    if result.outcome in ("sent", "kept", "queued") or (
            result.outcome == "skipped" and is_once_accepted_skip(result.detail)):
        if result.outcome == "sent":
            record_sent(key, options.to, partial(body_text, options), options.result_context)
        else:
            record_once(key)
        if result.outcome in ("kept", "queued"):
            return result._replace(detail=DURABLE_ACCEPTANCE + result.detail)
    elif result.outcome in ("failed", "refused", "held", "closed", "absent") and not isinstance(
            result, (UncertainRelayDelivery, WorkerMessageUnconfirmed)):
        state = read_key_states().get(key, {"last": {}})
        if "once_remote" in state:
            return Result("pending", ONCE_REMOTE_UNCONFIRMED)
        if state.get("once_delivery_interrupted"):
            return Result("pending", "the earlier delivery was interrupted")
        return result._replace(detail=BEFORE_ACCEPTANCE + result.detail)
    return result


def _roster_announcement(options: Options) -> bool:
    return (options.message_kind is review_hold.SessionMessageKind.USER_ANNOUNCEMENT
            and isinstance(options.scope, LocalOnly)
            and isinstance(options.selection, RosterLookup)
            and options.to.startswith((SESSION_PREFIX, CODEX_PREFIX, SOCKET_PREFIX, WORKER_PREFIX))
            and not (options.key or options.owner_generation or options.delivery_id
                     or options.broadcast_retry or options.director_release))


def send_with_membership(options: Options) -> Result:
    try:
        membership = (staff.snapshot() if options.to != USER
                      else staff.StaffSnapshot(()))
    except staff.StaffUnreadable as error:
        reason = f"staff lookup for {options.to!r}: {error}"
        membership = staff.StaffSnapshot((), completeness=staff.StaffCompleteness.INCOMPLETE)
        if not _roster_announcement(options) and keeps_failed_send(options):
            sender = options.sender or default_sender()
            body = body_text(options)
            return archive_failed_message(options.to, sender, body, reason, failure_receipt(options, sender, body),
                                          context=options.result_context)
        print(f"send.py: {reason}", file=sys.stderr)
        if not _roster_announcement(options):
            raise RecipientStaffLookupFailed(reason) from error
    if not isinstance(options.recipient_identity, LogicalRecipientIdentity):
        return _send(options, membership=membership)
    identity = Message(options.recipient_identity.name, options.sender or default_sender(),
                       options.summary or "", "", options.key, sent_header="")
    with delivery_turn(identity) as acquired:
        if not acquired:
            return Result("retry", f"key {options.key!r} has a delivery in progress; retry")
        return _send(options, membership=membership)


def _prompt_pane(place: HerdrPlace, text: str, *, target: str, timeout: float,
                 before_prompt: Callable[[], None] = lambda: None,
                 acceptance: SendAcceptance = ORDINARY_SEND_ACCEPTANCE) -> None:
    """Submit text and require the selected pane to start a turn."""
    from scripts.herdr import pane_reader, herdr

    def submission_starts() -> None:
        acceptance.start()
        before_prompt()

    submission = herdr.TrackedPromptSubmission(submission_starts)
    try:
        client = herdr.Herdr(place.session)
        proof = herdr.SubmitStarts(int(timeout * 1000))
        client.prompt(place.pane, text, target=target, proof=proof, on_submission=submission)
    except (herdr_types.HerdrFailure, OSError) as error:
        if not submission.may_have_submitted:
            raise pane_reader.HerdrCommandNotStarted(str(error)) from error
        raise


@dataclass(frozen=True)
class WorkerResultProbe:
    marker: str

    def received(self, worker: staff.StaffRow, membership: staff.StaffSnapshot) -> bool:
        from scripts.lib.script_envelope import SCRIPT_ENVELOPE_END, SCRIPT_ENVELOPE_START
        from scripts.production import worker_admission

        backend = membership.backends.get(worker.id, staff.BACKEND_UNAVAILABLE)
        if isinstance(backend, staff.BackendUnavailable):
            raise ValueError("worker transcript backend is unavailable")
        source = worker_admission.transcript_source(worker, backend)
        incomplete = False
        for entry in worker_admission.transcript_entries(source, set()):
            operation_deadline.check()
            if isinstance(entry, worker_admission.TornTranscriptRecord):
                incomplete = True
                continue
            if not entry.startswith("user:\n"):
                continue
            body = entry.removeprefix("user:\n")
            if body.lstrip().startswith(SCRIPT_ENVELOPE_START) and not body.rstrip().endswith(SCRIPT_ENVELOPE_END):
                continue
            if self.marker in body.splitlines():
                return True
        if incomplete:
            raise ValueError("worker transcript has incomplete records")
        return False


@dataclass(frozen=True)
class LegacyWorkerBatchPrompt:
    key: str

    @property
    def marker(self) -> str:
        return f"Batch receipt: {self.key}"

    def record_target(self, worker: staff.StaffRow) -> None:
        with key_states(require_readable=True) as states:
            state = states.setdefault(self.key, {"last": {}})
            state["legacy_worker_pane"] = LegacyWorkerPaneTarget(
                worker=str(worker.id), session=str(worker.current_session))
            state["batch_submission"] = PreparedBatchSubmission(stage="prepared")


class OrdinaryWorkerPrompt(Enum):
    SEND = "the prompt has no batch receipt"


def legacy_worker_prompt_received(key: str, target: LegacyWorkerPaneTarget) -> bool:
    try:
        membership = staff.local_snapshot()
        worker = membership.by_id(staff.StaffId(target["worker"]))
        if worker is not None:
            original = replace(worker, current_session=staff.StaffId(target["session"]))
            return WorkerResultProbe(LegacyWorkerBatchPrompt(key).marker).received(original, membership)
    except TimeoutError:
        raise
    except (OSError, ValueError, staff.StaffRefused):
        pass
    return False


def deliver_worker_text(worker: staff.StaffRow, membership: staff.StaffSnapshot, text: str, *,
                        sender: str, timeout: float, reason: str = "",
                        selection: RecipientSelection | NoFixedStaffLookup = NO_FIXED_STAFF_LOOKUP,
                        review_text: str = "", skip_closed: bool = False,
                        batch_prompt: LegacyWorkerBatchPrompt | OrdinaryWorkerPrompt = OrdinaryWorkerPrompt.SEND,
                        acceptance: SendAcceptance = ORDINARY_SEND_ACCEPTANCE,
                        announcement: bool = False, retry_worker: bool = False,
                        handoff_key: str = "",
                        ) -> Result:
    """Deliver to a proved pane or retain the message through its holder."""
    from scripts.herdr import pane_reader, herdr, worker_panes

    holder = membership.parent_of(worker)
    if holder is None:
        return Result("failed", f"{worker.name}: worker holder is unavailable", receiver=staff_queue_key(worker.id))

    def send_to_holder(fallback_reason: str, body: str) -> Result:
        address = f"session:{holder.current_session}"
        options = parse(["--here", "--to", address, "--from", sender, "--timeout", str(timeout),
                         "--text", f"Worker {worker.name}: {one_line(fallback_reason)}\n{body}"])
        options = options._replace(selection=WorkerHolderRecipient(address, holder.id))
        if handoff_key:
            return send(options._replace(key="kept-handoff:" + handoff_key, once_per_key=True, kept_handoff=True))
        return _send(options, membership=membership)

    if not reason:
        state = next((item for item in worker_panes.observe(holder.id, membership) if item.row.id == worker.id), None)
        if isinstance(state, worker_panes.OpenWorker):
            ordinary_states = (herdr.AgentStatus.WORKING, herdr.AgentStatus.IDLE, herdr.AgentStatus.DONE)
            # The prompt still checks the worker's native identity when the status is unknown.
            open_with_unknown_status = announcement and state.status is herdr.AgentStatus.UNKNOWN

            def check_message_status() -> None:
                if not open_with_unknown_status:
                    status = prompt_client.readiness(state.pane)["agent_status"]
                    if status not in ordinary_states:
                        raise herdr_types.HerdrFailure(f"worker is {status.value}")
                if isinstance(acceptance, StaffTransportAcceptance):
                    acceptance.start()

            submission = herdr.TrackedPromptSubmission(check_message_status)
            if state.status in ordinary_states or open_with_unknown_status:
                fixed_message = isinstance(selection, FixedStaffLookup)
                fixed_client = herdr.Herdr(herdr.shared_session()) if fixed_message else None
                batch_target_saved = False
                try:
                    prompt_client = fixed_client if fixed_client is not None else herdr.Herdr(herdr.shared_session())
                    if isinstance(selection, FixedStaffLookup):
                        current = _current_staff_session(selection, ExpectedStaffSession(worker.current_session))
                        if isinstance(current, RecipientLookupFailed):
                            return Result("failed", current.reason)
                    prompt_text = review_text or text
                    proof = herdr.SubmitStarts(int(timeout * 1000))
                    if isinstance(batch_prompt, LegacyWorkerBatchPrompt):
                        prompt_text += f"\n\n{batch_prompt.marker}"
                        batch_prompt.record_target(worker)
                        batch_target_saved = True
                        mark_batch_submitting(batch_prompt.key)
                    prompt_client.prompt(state.pane, prompt_text, target=str(worker.current_session),
                                         proof=proof, on_submission=submission)
                    _save_transport_proof(acceptance, "accepted")
                    if isinstance(batch_prompt, LegacyWorkerBatchPrompt):
                        record_once(batch_prompt.key)
                    return PaneTextDelivered("sent", f"worker {worker.name} at {state.pane}")
                except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
                    reason = str(error) or type(error).__name__
                    if isinstance(error, pane_reader.HerdrCommandNotStarted):
                        _save_transport_proof(acceptance, "rejected")
                    if isinstance(batch_prompt, LegacyWorkerBatchPrompt):
                        if submission.may_have_submitted:
                            return UncertainBatchDelivery("pending", reason)
                        if batch_target_saved:
                            retry_batch_submission(batch_prompt.key)
                        return Result("failed", reason)
                    if submission.may_have_submitted:
                        return WorkerMessageUnconfirmed("failed",
                            f"worker message delivery unconfirmed: {reason}. "
                            + "The message may already have arrived. Do not resend it.")
            else:
                reason = f"worker is {state.status.value}"
        elif state is None:
            reason = "worker observation is unavailable"
        elif isinstance(state, (worker_panes.ProcessUnknownWorker, worker_panes.UncertainWorker)):
            reason = state.reason
        else:
            if skip_closed:
                return RecipientClosed(f"codex:{worker.current_session}").as_result()
            reason = "worker is stopped" if isinstance(state, worker_panes.StoppedWorker) else "worker pane is closed"
    if retry_worker:
        return Result("retry", reason)
    if isinstance(selection, FixedStaffLookup):
        return Result("failed", reason)
    return send_to_holder(reason, text)


REVIEW_HANDOFF_READ = "the review handoff record was read"


def review_wait_reason(result: Result, key: str, person: str) -> Result:
    if isinstance(result, PauseHandoff):
        return result._replace(not_arrived="The recipient is paused.")
    if isinstance(result, BatchHandoff) and person:
        _, due = review_hold.overdue_messages(review_hold.BatchRecipientKey(person), now().timestamp())
        if any(item.key == key for item in due):
            return result._replace(not_arrived="The retry deadline passed.")
    return result


def review_handoff(key: str, address: str, staff_id: str, session: str) -> Result:
    states = read_key_states(require_readable=True)
    state = states.get(key, {"last": {}})
    timestamp = state["last"].get(address)
    if timestamp is not None:
        wait = accepted_wait(state, address, timestamp)
        if wait is not HandoffWait.HELD:
            result = forwarded_handoff("skipped", ONCE_ACCEPTED, wait, NO_FAILED_PUSH, "")
            if wait is HandoffWait.QUEUED:
                return result._replace(not_arrived=review_delay(states, state.get("review_notices", {}).get(address, "")))
            return review_wait_reason(result, key, staff_id)
    batches = (review_hold.BatchRecipientKey(staff_id), review_hold.BatchRecipientKey.director(session))
    if any(review_hold.producer_key_is_saved(batch, key) for batch in batches):
        return review_wait_reason(BatchHandoff("skipped", ONCE_ACCEPTED), key, staff_id)
    if timestamp is None:
        raise ValueError("No saved handoff record.")
    return Result("skipped", ONCE_ACCEPTED)


def _staff_accepted_skip(options: Options, owner: staff.StaffOwner, delivery_id: str) -> Result:
    # The shared receipt proves acceptance even if Send cannot read the wait.
    if not options.review_delivery:
        return Result("skipped", ONCE_ACCEPTED)
    accepted = Result("skipped", HANDOFF_UNREAD)
    address = (options.recipient_identity.name if isinstance(options.recipient_identity, LogicalRecipientIdentity)
               else staff_queue_key(owner.staff_id))
    key = options.key or delivery_id
    try:
        host = staff.worktree_host(owner.host)
        if host == staff.worktree_host(machine()):
            return review_handoff(key, address, owner.staff_id, owner.native_session)
        else:
            if isinstance(options.scope, LocalOnly) or (
                    isinstance(options.scope, NamedMachine) and staff.worktree_host(options.scope.host) != host):
                return accepted
            peer = machine_routes.machine_alias(host)
            if isinstance(peer, machine_routes.MachineNameRefused):
                return accepted
            command = f"{REMOTE} {shlex.join(['review-handoff', key, address, owner.staff_id, owner.native_session])}"
            code, out, _ = run(["ssh", "-o", "BatchMode=yes", peer.alias, command], "",
                               send_budget.remote_seconds(options.timeout))
            reply = send_outcome(code, out)
            if (isinstance(reply, UnconfirmedSendOutcome) or reply.header.outcome != "skipped"
                    or reply.header.detail != REVIEW_HANDOFF_READ):
                return accepted
            result = forwarded_handoff("skipped", ONCE_ACCEPTED, reply.header.wait, NO_FAILED_PUSH, "")
            return result._replace(not_arrived=reply.header.not_arrived)
    except (OSError, ValueError):
        return accepted


def reader_address(sender: str, membership: staff.StaffSnapshot, native: str = "") -> str:
    if native.startswith((SESSION_PREFIX, CODEX_PREFIX)) and sender == native.partition(":")[2]:
        return native
    if sender.startswith((SESSION_PREFIX, CODEX_PREFIX, STAFF_PREFIX)):
        return sender
    member = membership.resolve_member_reference(sender)
    return staff_queue_key(member.id) if isinstance(member, staff.StaffRow) else ""


def queued_reader(entry: QueuedMessage, membership: staff.StaffSnapshot) -> str:
    """Return an address only if its sender can still read a mailbox. The holder of the message notices reads the rest."""
    native = entry.get("sender_native_id", "unavailable")
    if not entry.get("implicit_sender"):
        address = reader_address(entry["from"], membership, native)
    elif "sender_staff_id" in entry:
        address = staff_queue_key(entry["sender_staff_id"])
    else:
        row = _relay_sender_row(read_sender_stamp(native), membership)
        address = (staff_queue_key(row.id) if isinstance(row, staff.StaffRow)
                   else reader_address(native, membership, native))
    if address and (not address.startswith(STAFF_PREFIX)
                    or membership.completeness is not staff.StaffCompleteness.COMPLETE
                    or membership.by_member_reference(address.removeprefix(STAFF_PREFIX)) is not None):
        return address
    if not address and not entry.get("implicit_sender") and not entry["from"].startswith(DEFAULT_SENDER):
        # The saved IDs of a program name the agent that started it. That agent did not write the message.
        return ""
    # A default name such as "send.py in unit" is no address. A removed or retired sender reads no mailbox.
    # The saved IDs can still identify a live sender.
    for reference in (entry.get("sender_staff_id", ""), native.partition(":")[2]):
        row = membership.by_member_reference(reference) if reference else None
        if row is not None and row.kind != "session":
            return staff_queue_key(row.id)
    return ""


def origin_stamp(origin: RuntimeSender | ForwardedSender | BatchSender) -> SenderStamp:
    if isinstance(origin, (RuntimeSender, ForwardedSender)) and origin.stamp is not None:
        return origin.stamp
    return sender_stamp()


def keeps_failed_send(options: Options) -> bool:
    """Keep a failed session message unless the caller owns recovery."""
    # The account move caller saves the prompt after it checks the transport evidence.
    if isinstance(options.acceptance, MovePromptAcceptance):
        return False
    # pass_notices keeps the original result until the director accepts it.
    if (isinstance(options.sender_origin, ForwardedSender) and isinstance(options.recipient_identity, LogicalRecipientIdentity)
            and options.recipient_identity.name.startswith(STAFF_PREFIX) and (options.key or "").startswith("worker-completion:")):
        return False
    # A broadcast with a receipt owns its retry.
    if options.delivery_id.startswith("broadcast:"):
        return False
    if options.once_per_key and options.sender == "shutdown" and options.summary == "agents lifecycle":
        return False
    if (options.to == USER or options.retains_body or options.review_delivery
            or not isinstance(options.selection, RosterLookup) or options.no_accounting):
        return False
    return True


def failure_receipt(options: Options, sender: str, body: str) -> str:
    receipt = text_hash(repr((options.to, sender, options.key, body)))
    return receipt if options.key else receipt + ":window"


PENDING_READER = staff.StaffId("pending-message-reader")


BROADCAST_RECOVERY = "missing-recipient:recover:"


LOCAL_BROADCAST = "Wait for the local broadcast report."
REMOTE_BROADCAST = "Wait for both broadcast reports."


def broadcast_targets(*groups: str) -> str:
    return ", ".join(dict.fromkeys(target for group in groups for target in group.split(", ") if target))


def broadcast_reported_locked(receipt: str) -> bool:
    states = read_key_states(require_readable=True)
    return any(states.get(f"missing-recipient:{role}:{receipt}", {"last": {}}).get("once_accepted")
               for role in ("owner", "alternate", "pending"))


def save_broadcast_failure(targets: str, sender: str, body: str, receipt: str, *,
                           reason: str = LOCAL_BROADCAST) -> None:
    """Keep the first deadline when concurrent sends add recipients."""
    if receipt.startswith("peer-report:broadcast:"):
        from scripts.message import broadcast_notices
        _, identifier, digest = receipt.removeprefix("peer-report:").split(":")
        _ = broadcast_notices.save_peer_notices(identifier, [f"{broadcast_notices.PEER_NOTICE}{digest} {targets}"])
        return
    address = staff_queue_key(PENDING_READER)
    path = queue_path(address)
    key = BROADCAST_RECOVERY + receipt
    with review_hold.lock_message_state(STATE / "broadcast-notices"), locked():
        if broadcast_reported_locked(receipt):
            return
        rows = _read_queue_rows(path)
        for index, row in enumerate(rows):
            if isinstance(row, ReadableQueueRow) and row.message["key"] == key:
                entry = row.message
                _ = entry.pop("kept_receipt", None)
                entry["summary"] = broadcast_targets(entry["summary"], targets)
                if reason != LOCAL_BROADCAST:
                    entry["reason"] = reason
                rows[index] = _new_queue_row(entry)
                break
        else:
            at = now()
            entry = _queue_entry(Message(address, sender, targets, body, key), reason, at)
            entry["stable_recipient"] = address
            entry["kept_after_busy"] = True
            entry["kept_id"] = uuid.uuid4().hex
            entry["kept_notice_at"] = at.timestamp() + conf.read("send").number("session_batch_minutes") * 60
            path.parent.mkdir(parents=True, exist_ok=True)
            _insert_queue_entry(rows, entry)
        _write_queue(path, rows)
    _ = review_hold.request_kept_delivery(PENDING_READER)


def defer_broadcast_notice(targets: str, sender: str, body: str, receipt: str) -> None:
    save_broadcast_failure(targets, sender, body, receipt, reason="The broadcast lost the peer reply.")


def finish_broadcast_notice(targets: str, sender: str, body: str, receipt: str, membership: staff.StaffSnapshot,
                            *, recovery: bool = False, reason: str = "The broadcast failed for these recipients.") -> Result:
    """Serialize the final report and the worker. Keep the pending row until the reader has a copy."""
    path = queue_path(staff_queue_key(PENDING_READER))
    key = BROADCAST_RECOVERY + receipt
    result = Result("skipped", ONCE_ACCEPTED)
    with review_hold.lock_message_state(STATE / "broadcast-notices"):
        with locked():
            pending = next((item for item in read_queue(path) if item["key"] == key), None)
            if recovery and pending is None:
                return result
            if pending is not None:
                targets = broadcast_targets(targets, pending["summary"])
            reported = broadcast_reported_locked(receipt)
        if targets and not reported:
            result = keep_for_reader(targets, sender, body, reason, receipt, membership,
                                     context=OrdinaryMessage.ORDINARY)
        if pending is not None:
            with locked():
                rows = [row for row in _read_queue_rows(path)
                        if not isinstance(row, ReadableQueueRow) or row.message["key"] != key]
                _rewrite_queue(path, rows)
    return result


def recover_broadcast_notice(entry: QueuedMessage) -> Result:
    from scripts.message import roster
    from scripts.message import broadcast_notices

    receipt = (entry["key"] or "").removeprefix(BROADCAST_RECOVERY)
    if entry["reason"] in (LOCAL_BROADCAST, REMOTE_BROADCAST):
        if now().timestamp() < entry.get("kept_notice_at", 0):
            return Result("retry", entry["reason"])
        if entry["reason"] == LOCAL_BROADCAST:
            return finish_broadcast_notice("", entry["from"], entry["text"], receipt, staff.authority_snapshot(),
                                           recovery=True)
    _, identifier, digest = receipt.split(":")
    host = roster.remote.other_machine()
    command = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/production/broadcast.py" --read-notices '
    targets = [entry["summary"]] if entry["summary"] else []
    reason = "The broadcast failed for these recipients."
    try:
        code, output, _ = peer_reach.run(host, [command + shlex.quote(identifier)],
                                         lambda args: run(args, "", delivery_timeout()))
        if code != 0:
            raise OSError("The peer report is unavailable.")
        lines = broadcast_notices.parse_peer_notices(output)
        prefix = f"{broadcast_notices.PEER_NOTICE}{digest} "
        targets.extend(f"{host} {line.removeprefix(prefix)}" for line in lines if line.startswith(prefix))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        if now().timestamp() < entry.get("kept_notice_at", 0):
            return Result("retry", "The peer report is unavailable.")
        targets.append(host)
        reason = f"The report from {host} is unavailable. Do not repeat the broadcast."
    return finish_broadcast_notice(", ".join(targets), entry["from"], entry["text"], receipt,
                                   staff.authority_snapshot(), recovery=True, reason=reason)


def archive_failed_message(target: str, sender: str, body: str, reason: str, receipt: str, *,
                           context: DeliveryContext) -> Result:
    if stopped_result(context):
        return Result("retry", "Only the original director can receive this result.")
    result = save_failed_message(target, sender, body, reason, receipt)
    if review_hold.request_kept_delivery(PENDING_READER):
        return ReaderNoticeRequested(result.outcome, result.detail)
    return result


def save_failed_message(target: str, sender: str, body: str, reason: str, receipt: str, *,
                        print_archive: bool = True) -> Result:
    archive = STATE / "undelivered-messages" / f"{text_hash(receipt)}.jsonl"
    original = Message(target, sender, "Delivery failure", body, receipt)
    _write_queue(archive, [_new_queue_row(_queue_entry(original, reason, now()))])
    detail = f"{reason} Archived the message in {archive}"
    if print_archive:
        print(f"send.py: {detail}", file=sys.stderr)
    address = staff_queue_key(PENDING_READER)
    pending = Message(address, sender, target, body,
                      "missing-recipient:pending:" + receipt, once_per_key=True)
    enqueue(pending, reason, now(), recipient=StableRecipient(address), kept_after_busy=True,
            membership=staff.StaffSnapshot((), completeness=staff.StaffCompleteness.INCOMPLETE))
    return Result("kept", detail)


def reader_matches(reader: staff.StaffRow, target: str) -> bool:
    addresses = {reader.id, reader.name, staff_queue_key(reader.id), f"session:{reader.current_session}",
                 f"codex:{reader.current_session}"}
    for item in target.split(", "):
        native = item.partition(" ")[2]
        if item in addresses or native.startswith((STAFF_PREFIX, SESSION_PREFIX, CODEX_PREFIX)) and native in addresses:
            return True
    return target in addresses


def message_notice_holder(membership: staff.StaffSnapshot) -> staff.StaffRow:
    """Use the holder of the unrouted alerts while no single member holds the message notices."""
    try:
        return staff.require_duty_holder(membership, staff.Duty.MESSAGE_OWNER_NOTICES)
    except staff.StaffRefused as refused:
        try:
            return staff.require_duty_holder(membership, staff.Duty.UNROUTED_ALERTS)
        except staff.StaffRefused:
            raise refused from None


def notice_reader(membership: staff.StaffSnapshot, target: str,
                  director: staff.StaffRow | None = None) -> tuple[staff.StaffRow, str]:
    reader = director or message_notice_holder(membership)
    if reader_matches(reader, target):
        reader = staff.require_duty_holder(membership, staff.Duty.UNROUTED_ALERTS)
        if reader_matches(reader, target):
            raise staff.StaffRefused("The reader cannot receive its own failure notice.")
        return reader, "alternate"
    return reader, "director" if director else "owner"


def second_notice_reader(membership: staff.StaffSnapshot, *used: str) -> staff.StaffRow | None:
    """Find a duty holder that did not get the notice. While a duty has no holder, raise the refusal and keep the notice."""
    refused: staff.StaffRefused | None = None
    for duty in (staff.Duty.UNROUTED_ALERTS, staff.Duty.MESSAGE_OWNER_NOTICES):
        try:
            reader = staff.require_duty_holder(membership, duty)
        except staff.StaffRefused as error:
            refused = error
            continue
        if not any(reader_matches(reader, address) for address in used):
            return reader
    if refused:
        raise refused
    return None


def keep_for_reader(target: str, sender: str, body: str, reason: str, receipt: str,
                    membership: staff.StaffSnapshot, director: staff.StaffRow | None = None, *,
                    context: DeliveryContext) -> Result:
    """Give the reader one durable copy. The owner notice cannot create another notice."""
    if stopped_result(context):
        return Result("retry", "Only the original director can receive this result.")
    try:
        reader, role = notice_reader(membership, target, director)
    except staff.StaffRefused as error:
        return archive_failed_message(target, sender, body, f"{reason} {error}", receipt, context=context)
    key = f"missing-recipient:{role}:{receipt}"
    return queue_reader_notice(reader, membership, key, target, sender, reason, body)


class ReaderNoticeRequested(Result):
    """The release inbox has the request for this queued notice."""


def queue_reader_notice(reader: staff.StaffRow, membership: staff.StaffSnapshot, key: str, target: str,
                        sender: str, reason: str, body: str) -> Result:
    address = staff_queue_key(reader.id)
    text = f"Delivery to {target} from {sender}. {reason}\n{body}"
    notice = Message(address, "send.py", "Delivery notice", text, key, once_per_key=True)
    enqueue(notice, "delivery notice", now(), recipient=StableRecipient(address),
            membership=membership, kept_after_busy=True, notice_targets=target)
    detail = f"Saved the message for {address}. {reason}"
    if review_hold.request_kept_delivery(reader.id):
        return ReaderNoticeRequested("kept", detail)
    return Result("kept", detail)


class StaleContinuation(Result):
    """A different reader cannot accept a resume continuation."""


def _send(options: Options, *, membership: staff.StaffSnapshot) -> Result:
    if (isinstance(options.selection, RosterLookup) and options.to.startswith(SESSION_PREFIX)
            and not isinstance(options.scope, NamedMachine)):
        alias = membership.session_alias(options.to.removeprefix(SESSION_PREFIX))
        if alias is not None:
            options = options._replace(selection=RosterLookup(staff_queue_key(alias.id)))
    if isinstance(options.sender_origin, RuntimeSender) and options.sender_origin.stamp is None and options.to != USER:
        options = options._replace(sender_origin=RuntimeSender(sender_stamp()))
    if not keeps_failed_send(options):
        try:
            return _attempt_send(options, membership=membership)
        except RecipientNameAmbiguous as error:
            if not options.report_recipient:
                raise
            print("SEND_RECIPIENT_AMBIGUOUS", file=sys.stderr)
            return Result("refused", error.reason)
    failures: list[tuple[Message, datetime, Route, str]] = []
    text = body_text(options)
    try:
        result = _attempt_send(options._replace(text=text, failure_log=failures), membership=membership)
    except (RecipientNameMissing, RecipientNameAmbiguous) as error:
        return Result("refused", error.reason)
    except RecipientResolutionFailed as error:
        result = Result("failed", error.reason)
    uncertain = (isinstance(result, (UncertainRelayDelivery, WorkerMessageUnconfirmed))
                 and not isinstance(result, (UnconfirmedRepeatDelivery, ArchivedRemoteReply)))
    if result.outcome not in ("failed", "refused") and not uncertain:
        return result
    if isinstance(result, (StaleContinuation, UnknownPeerRecipient)):
        if failures:
            message, started, route, _ = failures[-1]
            log(message, result, started, route)
        return result
    if failures:
        message, started, route, host = failures[-1]
    else:
        message = Message(options.to, options.sender or default_sender(), options.summary or "", text, options.key,
                          stamp=origin_stamp(options.sender_origin), message_kind=options.message_kind)
        started, route, host = now(), NO_CLAUDE_ROUTE, ""
    target = resolve_staff_recipient(options.to, membership)
    director = None
    if isinstance(target, staff.StaffRow) and isinstance(target.parent, staff.ReportsTo):
        director = membership.by_id(target.parent.id)
        if director == target:
            director = None
    receipt = failure_receipt(options, message.sender, text)
    reason = result.detail
    broadcast = options.broadcast_notice
    if broadcast and not uncertain:
        if (identifier := os.environ.get("BROADCAST_NOTICE_ID")) and broadcast.startswith(f"broadcast:{identifier}:"):
            broadcast = "peer-report:" + broadcast
        save_broadcast_failure(options.to, message.sender, text, broadcast)
    address = ""
    if (result.outcome == "failed" and _pause_delivery(message) is PauseDelivery.ORDINARY
            and not isinstance(result, (UncertainRelayDelivery, WorkerMessageUnconfirmed, ArchivedReply,
                                        UnverifiedRecipient, RefusedRelayRequest))):
        if isinstance(target, staff.StaffRow):
            address = options.to if options.to.startswith((SESSION_PREFIX, CODEX_PREFIX)) else staff_queue_key(target.id)
        elif host and message.to.startswith((SESSION_PREFIX, CODEX_PREFIX, STAFF_PREFIX)):
            address = message.to
        elif failures and message.to.startswith((SESSION_PREFIX, CODEX_PREFIX)) and (
                isinstance(message.claude_attempt, ClaudeDeliveryAttempt) or not isinstance(result, RecipientNotReached)):
            address = message.to
        if address:
            owner = "peer:" + uuid.uuid4().hex if host else address
            original = replace(message, to=address, text=text, key=options.key, once_per_key=options.once_per_key)
            enqueue(original, reason, started, recipient=StableRecipient(owner), order=new_queue_order(),
                    membership=membership, kept_after_busy=True, retry_after_failure=True, peer_host=host,
                    broadcast_notice=broadcast)
            _ = review_hold.request_kept_delivery(staff.StaffId(owner.removeprefix(STAFF_PREFIX)))
    if uncertain:
        reason = f"Delivery remains unconfirmed. Do not resend the message. {reason}"
    if options.broadcast_notice and not uncertain:
        # The broadcast collects the failures for this body on both machines.
        print("BROADCAST_NOTICE", file=sys.stderr)
        notice = Result("kept", f"Saved the message for {address}. {reason}") if address else result
    else:
        notice = keep_for_reader(options.to, message.sender, text, reason, receipt, membership, director, context=options.result_context)
    # A reader cannot confirm the original submission. Leave its receipt open for the next check.
    if not uncertain:
        result = notice._replace(arrival=result.arrival)
    elif options.once_per_key and options.key:
        with key_states(require_readable=True) as states:
            state = states.get(options.key)
            if state is not None and "once_remote" in state:
                state["once_remote_notified"] = True
    if failures or result.outcome != "pending":
        log(message, result, started, route)
    if uncertain and notice.outcome == "kept":
        log(message, notice, now(), kept_event="reader")
    if failures:
        watch_postmaster_result(message, route)
    return result


def _attempt_send(options: Options, *, membership: staff.StaffSnapshot) -> Result:
    with ExitStack() as notices, ExitStack() as delivery_access:
        origin = options.sender_origin
        if isinstance(origin, ForwardedSender) and not isinstance(origin.relay_staff, NoStaffSender):
            _ = delivery_access.enter_context(relay_from_staff(origin.relay_staff))
        if options.broadcast_retry:
            membership = staff.authority_snapshot()
        ownership = _staff_delivery_owner(options, membership)
        if options.broadcast_retry and isinstance(ownership, NoStaffRecipient):
            return Result("skipped", BROADCAST_RECIPIENT_CHANGED)
        delivery_id = options.delivery_id
        if (not delivery_id and options.kept_entry is None and options.key
                and (options.once_per_key or options.key.startswith("worker-completion:"))):
            delivery_id = options.key
        if (isinstance(ownership, (staff.OwnerFenced, staff.OwnerStopped)) and delivery_id
                and not options.owner_generation and staff.delivery_recorded(ownership.owner.staff_id, delivery_id)):
            return _staff_accepted_skip(options, ownership.owner, delivery_id)
        if isinstance(ownership, staff.OwnerStopped) and options.kept_entry is not None:
            return KeptRecipientOffline("retry", ownership.reason)
        if isinstance(ownership, (staff.OwnerFenced, staff.OwnerUnproved, staff.OwnerStopped)):
            return RecipientNotReached("failed", ownership.reason)
        if not isinstance(ownership, staff.StaffOwner):
            if options.owner_generation or (isinstance(ownership, staff.LegacyOwner)
                    and is_test_kind(ownership.row.kind) and options.to.startswith(STAFF_PREFIX)
                    and delivery_id.startswith("broadcast:")):
                return RecipientNotReached("failed", "the recipient has no owner generation")
            return _send_with_review(options, membership, delivery_access, notices)
        if options.owner_generation and options.owner_generation != ownership.generation:
            return RecipientNotReached("failed", "the recipient owner generation changed")
        if delivery_id and (not isinstance(options.recipient_identity, LogicalRecipientIdentity) or options.key is None):
            identity = staff_queue_key(ownership.staff_id)
            message = Message(identity, "", "", "", options.key or delivery_id, sent_header="")
            if not delivery_access.enter_context(delivery_turn(message)):
                return Result("retry", f"delivery {delivery_id!r} is in progress")
            options = options._replace(recipient_identity=LogicalRecipientIdentity(identity))
        if delivery_id and staff.delivery_recorded(ownership.staff_id, delivery_id):
            return _staff_accepted_skip(options, ownership, delivery_id)
        return _send_staff_owned(options, ownership, delivery_id, membership, delivery_access, notices)


def _send_staff_owned(options: Options, ownership: staff.StaffOwner, delivery_id: str, membership: staff.StaffSnapshot,
                      delivery_access: ExitStack, notices: ExitStack) -> Result:
    while True:
        if options.owner_generation and options.owner_generation != ownership.generation:
            return RecipientNotReached("failed", "the recipient owner generation changed")
        try:
            staff.require_current_owner(ownership)
        except staff.StaffRefused as error:
            return RecipientNotReached("failed", str(error))
        selection = FixedStaffLookup(ownership.staff_id, ownership.row.kind, ownership)
        qualified = options._replace(selection=selection, owner_generation=ownership.generation,
                                     delivery_id=delivery_id, key=options.key or delivery_id or None)
        if not delivery_id or staff.worktree_host(ownership.host) != staff.worktree_host(machine()):
            return _send_with_review(qualified, membership, delivery_access, notices, owner=ownership)
        try:
            reservation = staff.reserve_delivery(ownership, delivery_id)
        except staff.StaffRefused as error:
            return RecipientNotReached("failed", str(error))
        if isinstance(reservation, staff.DeliveryRecorded):
            return _staff_accepted_skip(options, ownership, delivery_id)
        if isinstance(reservation, staff.DeliveryReservation):
            return _send_reserved(qualified, ownership, membership, delivery_access, notices, reservation)
        pending = reservation.reservation
        match pending.attempt.proof:
            case "accepted":
                return (_staff_accepted_skip(options, ownership, delivery_id) if _confirm_reserved_delivery(pending)
                        else Result("pending", f"delivery {delivery_id!r} has no saved acceptance"))
            case "rejected":
                if not staff.release_delivery(pending):
                    return Result("retry", f"delivery {delivery_id!r} changed before retry")
                membership = staff.snapshot()
                updated = staff.resolve_owner(membership, ownership.staff_id)
                if isinstance(updated, (staff.OwnerFenced, staff.OwnerStopped, staff.OwnerUnproved)):
                    return RecipientNotReached("failed", updated.reason)
                if not isinstance(updated, staff.StaffOwner):
                    return RecipientNotReached("failed", "the recipient has no owner generation")
                ownership = updated
            case "unproved":
                if _recover_staff_relay(options, ownership, pending):
                    return _staff_accepted_skip(options, ownership, delivery_id)
                return Result("pending", _staff_delivery_uncertainty(delivery_id))


def _recover_staff_relay(options: Options, ownership: staff.StaffOwner, pending: staff.DeliveryReservation) -> bool:
    # The staff receipt identifies the replay. The original key identifies the relay attempt.
    origin = options.sender_origin
    key = options.key
    if not isinstance(origin, ForwardedSender) or key is None:
        return False
    if options.kept_entry is None and not key.startswith("worker-completion:"):
        return False
    address = staff_queue_key(ownership.staff_id)
    sender = options.sender or default_sender()
    shown = options.shown_sender.text if isinstance(options.shown_sender, ShownSender) else sender
    message = Message(address, sender, "", body_text(options).rstrip("\n"), key, shown,
                      stamp=origin.stamp, urgent=options.urgent)
    if not recover_relay_body(message, StableRecipient(address), (address, ownership.native_address), options.timeout):
        return False
    return staff.mark_delivery_proof(pending, "accepted") and _confirm_reserved_delivery(pending)


def _staff_delivery_uncertainty(delivery_id: str) -> str:
    return f"delivery {delivery_id!r} is uncertain"


def _confirm_reserved_delivery(reservation: staff.DeliveryReservation) -> bool:
    try:
        return staff.confirm_delivery(reservation)
    except (OSError, staff.StaffRefused):
        return False


def _send_reserved(options: Options, ownership: staff.StaffOwner, membership: staff.StaffSnapshot,
                   delivery_access: ExitStack, notices: ExitStack, reservation: staff.DeliveryReservation) -> Result:
    transport = StaffTransportAcceptance(reservation, options.acceptance)
    delivery_id = reservation.delivery_id
    result: Result
    try:
        result = _send_with_review(options._replace(acceptance=transport), membership, delivery_access, notices,
                                   owner=ownership)
    except DeliveryReservationLost as error:
        if staff.delivery_recorded(ownership.staff_id, delivery_id):
            return _staff_accepted_skip(options, ownership, delivery_id)
        return Result("retry", str(error))
    if transport.proof == "accepted":
        if _confirm_reserved_delivery(reservation):
            if result.outcome in ("sent", "skipped", "queued", "kept"):
                return result
            return _staff_accepted_skip(options, ownership, delivery_id)._replace(arrival=result.arrival)
        return Result("pending", f"{_staff_delivery_uncertainty(delivery_id)}: cannot confirm saved acceptance", arrival=result.arrival)
    if transport.proof == "rejected":
        _ = staff.release_delivery(reservation)
        return result
    if transport.started:
        pending = UncertainRelayDelivery if isinstance(result, (UncertainRelayDelivery, WorkerMessageUnconfirmed)) else Result
        return pending("pending", f"{_staff_delivery_uncertainty(delivery_id)}: {result.detail}", arrival=result.arrival)
    if result.outcome == "skipped" and is_once_accepted_skip(result.detail):
        if staff.delivery_recorded(ownership.staff_id, delivery_id):
            return result
        return Result("pending", f"delivery {delivery_id!r} has no saved acceptance", arrival=result.arrival)
    if result.outcome in ("sent", "queued", "kept"):
        return Result("pending", f"delivery {delivery_id!r} has no saved acceptance", arrival=result.arrival)
    return result


def _staff_delivery_owner(options: Options, membership: staff.StaffSnapshot
                          ) -> staff.OwnerResolution | NoStaffRecipient:
    selection = options.selection
    if isinstance(selection, FixedStaffLookup):
        row = membership.by_id(selection.to)
        if row is not None and row.kind != selection.kind:
            return NoStaffRecipient()
    elif isinstance(selection, WorkerHolderRecipient):
        row = membership.by_id(selection.staff_id)
    elif isinstance(selection, ForwardedConversation) or options.to == USER:
        return NoStaffRecipient()
    elif options.to.startswith((SESSION_PREFIX, CODEX_PREFIX, SOCKET_PREFIX)):
        identity = options.recipient_identity
        if (not isinstance(options.sender_origin, ForwardedSender)
                or options.key is None or not options.key.startswith("worker-completion:")
                or not isinstance(identity, LogicalRecipientIdentity) or not identity.name.startswith(STAFF_PREFIX)):
            return NoStaffRecipient()
        # Pass notices already store the director ID and the dispatch key together.
        row = membership.by_id(staff.StaffId(identity.name.removeprefix(STAFF_PREFIX)))
    elif options.to.startswith(STAFF_PREFIX):
        row = membership.by_id(staff.StaffId(options.to.removeprefix(STAFF_PREFIX)))
    else:
        if not any(is_test_kind(member.kind) or isinstance(staff.resolve_owner(membership, member.id), staff.OwnerFenced)
                   for member in membership.rows):
            return NoStaffRecipient()
        row = resolve_staff_recipient(options.to, membership)
    if not isinstance(row, staff.StaffRow):
        return NoStaffRecipient()
    ownership = staff.resolve_owner(membership, row.id)
    if is_test_kind(row.kind):
        return ownership
    # A live row names its old session while a switch fences it. Keep the message for the new session.
    # A refusal here goes back to the page as a failed send. The user's words use the ordinary route.
    return ownership if isinstance(ownership, staff.OwnerFenced) and not ordinary_review(options) else NoStaffRecipient()


def _resolve_owner_route(owner: staff.StaffOwner, scope: RecipientResolutionScope,
                         observed: roster.Roster) -> DeliveryRoute:
    from scripts.message import roster

    host = staff.worktree_host(owner.host)
    if isinstance(scope, NamedMachine) and staff.worktree_host(scope.host) != host:
        return RecipientLookupFailed(f"{owner.staff_id}: the current owner is on {host}")
    if host != staff.worktree_host(machine()):
        if isinstance(scope, LocalOnly):
            return RecipientLookupFailed(f"{owner.staff_id}: the current owner is on {host}")
        peer = machine_routes.machine_alias(host)
        if isinstance(peer, machine_routes.MachineNameRefused):
            return RecipientLookupFailed(peer.reason)
        return RemoteDelivery(peer.alias, staff_queue_key(owner.staff_id))
    if base_kind(owner.row.kind) == "worker":
        return PaneWorkerRecipient(owner.row)
    if owner.family == "claude":
        return ClaudeRecipient(owner.native_address)
    matches = [entry for entry in observed.entries if entry.thread == roster.CodexThread(owner.native_session)
               and isinstance(entry.reach, roster.Messageable)]
    if len(matches) == 1:
        return _messageable_recipient(matches[0])
    if any(entry.reach == roster.WaitingForCodexClient(owner.native_address) for entry in observed.entries):
        return CodexClientAbsent(f"{owner.native_address} waits for a Codex client", temporary=True)
    return RecipientLookupFailed(f"{owner.native_address}: current Codex route is unproved", temporary=True)


def _receiving_director(route: DeliveryRoute, recipient: ClaudeRecipientIdentity | NoRelayReplyMailbox,
                        member: staff.StaffRow | NoStaffRecipient, membership: staff.StaffSnapshot
                        ) -> staff.StaffRow | NoStaffRecipient:
    if isinstance(route, (RemoteDelivery, UserDelivery)):
        return NoStaffRecipient()
    if isinstance(recipient, RelayProcessRecipient):
        return NoStaffRecipient()
    if isinstance(recipient, StaffClaudeRecipient):
        return director_recipient(membership.by_id(recipient.staff_id))
    if isinstance(recipient, ConversationRecipient):
        return director_recipient(membership.by_current_session(recipient.conversation))
    if isinstance(route, (CodexPaneRecipient, CodexSessionRecipient)):
        return director_recipient(membership.by_current_session(route.thread_id))
    return director_recipient(member if isinstance(member, staff.StaffRow) else None)


class PauseDelivery(Enum):
    ORDINARY = "ordinary message"
    NOTICE = "pause notice"
    CONTINUATION = "resume continuation"
    FOLLOWUP = "pause follow-up"


def _pause_delivery(message: Message) -> PauseDelivery:
    if message.sender != "shutdown" or message.summary != "agents lifecycle" or message.urgent:
        return PauseDelivery.ORDINARY
    if message.text == review_hold.PAUSE_NOTICE and message.key is None:
        return PauseDelivery.NOTICE
    if not message.once_per_key or message.key is None:
        return PauseDelivery.ORDINARY
    files = review_hold.PauseFiles.for_key(message.key)
    if files is None:
        return PauseDelivery.ORDINARY
    if message.key == files.followup_key:
        return PauseDelivery.FOLLOWUP if message.text == review_hold.PAUSE_FOLLOWUP_NOTICE.rstrip() else PauseDelivery.ORDINARY
    if message.text in (review_hold.PAUSE_CONTINUATION,
                        f"{review_hold.PAUSE_CONTINUATION} {review_hold.RESUME_WORKERS_NOTICE}"):
        return PauseDelivery.CONTINUATION
    from scripts.whoami import quota_state

    if message.text == f"{review_hold.PAUSE_CONTINUATION} {quota_state.no_worker_notice()}":
        return PauseDelivery.CONTINUATION
    return PauseDelivery.ORDINARY


def log_busy_reservations(key: review_hold.BatchRecipientKey, reason: str, *, only: str = "") -> None:
    try:
        state = review_hold.reservation_snapshot(key)
        timer = state.timer
        deadline = timer.release.epoch if isinstance(timer, review_hold.ScheduledProducerTimer) else None
        for batch in state.reservations:
            if not only or only == batch.receipt:
                log_release_wait(key.value, batch.receipt, reason, deadline)
    except review_hold.BATCH_READ_ERRORS as error:
        repeat_guard.warn(f"batch wait for {key.value}: {error}")


def release_producer_batch(key: review_hold.BatchRecipientKey, *,
                           urgent_id: str = "", timer_unit: str = "",
                           previous_session: str = "", worker: bool = False) -> Result:
    review_hold.prepare_message_keys(STATE, now())
    if key.value.startswith(review_hold.DIRECTOR_BATCH_PREFIX):
        return release_due_director_batches(key.value.removeprefix(review_hold.DIRECTOR_BATCH_PREFIX), timer=True)
    if not urgent_id:
        try:
            result = try_producer_batch(key, timer_unit=timer_unit, previous_session=previous_session, worker=worker)
        except review_hold.DirectorReleaseLockBusy as error:
            result = busy_release(error)
        if not timer_unit and isinstance(result, DirectorBatchLockBusy):
            log_busy_reservations(key, result.detail)
        return result
    deadline = time.monotonic() + min(1.0, delivery_timeout())
    while True:
        try:
            with review_hold.lock_message_state(STATE, timeout=max(0.0, deadline - time.monotonic())):
                pass
        except TimeoutError as error:
            return DirectorBatchLockBusy("kept", str(error))
        try:
            return try_producer_batch(key, urgent_id=urgent_id, deadline=deadline)
        except review_hold.DirectorReleaseLockBusy as error:
            # Another sender can take shared state after our check. Retry outside the conversation lock.
            if time.monotonic() >= deadline:
                return DirectorBatchLockBusy("kept", str(error))
        except TimeoutError as error:
            return DirectorBatchLockBusy("kept", str(error))


def batch_release_failure(identity: str, detail: str, *, previous_session: str = "") -> Result:
    """Log storage only when the saved group is readable. Keep the command error for the caller."""
    with suppress(*review_hold.BATCH_READ_ERRORS):
        keys = (review_hold.BatchRecipientKey(identity), *review_hold.legacy_review_keys(identity, previous_session))
        for key in keys:
            if review_hold.has_saved_review(key):
                body = f"Saved messages for {identity} remain in {key.state_path}."
                log(Message(identity, "send.py", "Batch release", body, None), Result("kept", detail), now())
                break
    return Result("failed", detail)


def missing_producer(identity: str, detail: str) -> Result:
    for key in review_hold.review_file_keys(identity):
        with suppress(*review_hold.BATCH_READ_ERRORS):
            for group in review_hold.claim_missing_producer_reports(key):
                body = f"Saved messages for {identity} remain in {key.state_path}."
                log(Message(identity, "send.py", "Batch release", body, f"missing-producer:{group}"),
                    Result("kept", detail), now())
    return Result("failed", detail)


def try_producer_batch(key: review_hold.BatchRecipientKey, *, urgent_id: str = "", deadline: float = math.inf,
                       timer_unit: str = "", previous_session: str = "", worker: bool = False) -> Result:
    identity = staff.StaffId(key.value)
    if timer_unit:
        report_overdue_messages(key)
    with ExitStack() as locks:
        if urgent_id:
            _ = locks.enter_context(review_hold.pause_lock(identity, timeout=max(0.0, deadline - time.monotonic())))
        elif timer_unit or worker:
            try:
                _ = locks.enter_context(review_hold.pause_lock(identity, timeout=0))
            except TimeoutError as error:
                return DirectorBatchLockBusy("kept", str(error))
        else:
            _ = locks.enter_context(review_hold.pause_lock(identity))
        membership = staff.authority_snapshot()
        row = membership.by_id(identity)
        if row is not None:
            if (isinstance(review_hold.batch_wait(row.kind), review_hold.NoBatchWait)
                    or isinstance(row.exited, staff.Exited) or isinstance(row.retirement, staff.RetiredProducer)):
                return missing_producer(key.value, f"staff ID {key.value} has no current producer or showrunner")
            previous = membership.by_current_session(previous_session) if previous_session else None
            if previous is not None and previous.id != row.id:
                return Result("refused", "the previous session belongs to another staff member")
            legacy = review_hold.staff_legacy_review_keys(identity, row.current_session, previous_session)
            keys = (key, *review_keys_for_owner(legacy, identity, membership))
            try:
                with review_hold.producer_release(wait_for_message_state=not urgent_id):
                    return release_review_files(keys, FixedStaffLookup.for_member(row, membership),
                                                review_hold.director_pause(row, directory=STATE),
                                                grouped=True, urgent_id=urgent_id, timer_unit=timer_unit)
            except review_hold.DirectorReleaseLockBusy as error:
                if urgent_id:
                    raise
                return busy_release(error)
    if timer_unit and review_hold.matches_producer_timer(key, timer_unit):
        return release_legacy_batch_timer(key, timer_unit, membership)
    return missing_producer(key.value, f"staff ID {key.value} has no current producer or showrunner")


def release_legacy_batch_timer(key: review_hold.BatchRecipientKey, unit: str,
                               membership: staff.StaffSnapshot) -> Result:
    owner = review_hold.migrated_batch_owner(key.value, unit)
    if owner is None:
        if key.state_path.exists():
            return missing_producer(key.value, f"staff ID {key.value} has no current producer or showrunner")
        review_hold.stop_producer_timer(unit)
        row = membership.by_current_session(key.value)
        if row is None:
            return Result("skipped", "no old review messages are due")
    else:
        row = membership.by_id(staff.StaffId(owner))
        if row is None:
            return missing_producer(owner, f"staff ID {owner} has no current review recipient")
    if isinstance(review_hold.batch_wait(row.kind), review_hold.NoBatchWait):
        return release_legacy_review(row.current_session, membership)
    return release_producer_batch(review_hold.BatchRecipientKey(row.id))


def release_batch_from_timer(key: review_hold.BatchRecipientKey, unit: str) -> Result:
    if not key.value.startswith(review_hold.DIRECTOR_BATCH_PREFIX):
        return release_producer_batch(key, timer_unit=unit)
    try:
        with review_hold.try_director_release_locks():
            if not review_hold.producer_timer_fired(key, unit):
                return Result("skipped", "the timer has no director group ready to release")
    except review_hold.DirectorReleaseLockBusy as error:
        with review_hold.try_director_release_locks():
            report_overdue_messages(key)
        result = DirectorBatchLockBusy("kept", str(error))
    else:
        result = release_producer_batch(key)
    if not isinstance(result, DirectorBatchLockBusy) and result.outcome in ("pending", "retry", "failed"):
        report_overdue_messages(key)
    report_group_wait(f"director group timer for {key.value}", result,
                      f"Retry every {review_hold.batch_retry_seconds()} seconds.")
    return result


def _group_wait_note(subject: str) -> Path:
    return STATE / "director-group-waits" / (hashlib.sha256(subject.encode()).hexdigest() + ".txt")


def report_group_wait(subject: str, result: Result, retry: str = "") -> None:
    """Write one line when a director group starts to wait for a busy lock, and one line when the wait ends.

    The timer tries again at each retry time. One line for each try filled the journal (List 2785).
    """
    note = _group_wait_note(subject)
    if isinstance(result, DirectorBatchLockBusy):
        note.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            descriptor = os.open(note, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return
        with os.fdopen(descriptor, "w") as handle:
            _ = handle.write(now().isoformat())
        line = (f"{subject}: {one_line(result.detail)}.", retry, "The next line comes when the wait ends.")
        print(" ".join(part for part in line if part), file=sys.stderr, flush=True)
        return
    if result.outcome not in ("sent", "queued", "kept", "skipped"):
        return
    try:
        started = datetime.fromisoformat(note.read_text())
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        started = None
    note.unlink(missing_ok=True)
    waited = "an unknown time" if started is None else f"{round((now() - started).total_seconds())} seconds"
    print(f"{subject}: the wait for the busy lock ended after {waited}: {result.outcome}.", file=sys.stderr, flush=True)


def is_director_queue_entry(row: QueueRow, receipt: str) -> bool:
    return isinstance(row, ReadableQueueRow) and row.message["key"] == receipt and queued_once(row.message)


def director_batch_queues(session: str, owner: staff.StaffId | review_hold.NoDirectorBatchOwner,
                          receipt: str, *, retry_paths: set[Path] | None = None) -> dict[Path, list[QueueRow]]:
    paths = [queue_path(f"session-{session}")]
    if not isinstance(owner, review_hold.NoDirectorBatchOwner):
        paths.append(queue_path(staff_queue_key(owner)))
    if retry_paths is not None:
        paths.extend(sorted(retry_paths.difference(paths)))
    matches: dict[Path, list[QueueRow]] = {}
    for path in paths:
        try:
            rows = _read_queue_rows(path)
            if any(isinstance(row, QueueRowNeedsInspection) for row in rows):
                raise ValueError("a queue row is unreadable")
        except (OSError, ValueError) as error:
            raise DirectorBatchQueueUnreadable(f"could not read group queue {path}: {error}") from error
        if any(isinstance(row, ReadableQueueRow) and row.message["key"] == receipt
               and (retry_paths is not None or queued_once(row.message)) for row in rows):
            matches[path] = rows
    return matches


def director_batch_receipt(batch: review_hold.ReservedMessageBatch, session: str,
                           owner: staff.StaffId | review_hold.NoDirectorBatchOwner, *,
                           director_kind: staff.Kind | None = None,
                           completion: ExitStack | None = None
                           ) -> ClaimGranted | RepeatAccepted | RepeatPending | DirectorBatchUndeliverable:
    queued = False
    with locked():
        states = read_key_states(require_readable=True)
        state = states.get(batch.receipt, {"last": {}})
        at_limit = state.get("director_relay_expired") or director_group_has_pending_claim(state)
        if not at_limit:
            if director_batch_queues(session, owner, batch.receipt):
                sync_folder(STATE / "queue")
                record_once_locked((batch.receipt,), states=states)
                queued = True
            elif state.get("once_accepted") or state.get("once_confirmed"):
                return RepeatAccepted(ONCE_ACCEPTED)
            elif state.get("once_remote") or state.get("once_delivery_interrupted"):
                return RepeatPending("the earlier group delivery is unconfirmed")
    if queued:
        if not isinstance(owner, review_hold.NoDirectorBatchOwner):
            membership = staff.authority_snapshot()
            if membership.by_id(owner) is None:
                if owner in membership.retirement_cleanup:
                    return RepeatPending("retirement must recover the director's unread group")
                return DirectorBatchUndeliverable("failed", "The director retired while the group was queued.")
        return RepeatAccepted(ONCE_ACCEPTED)
    retry = state.get("director_retry")
    if retry and not at_limit:
        if now().timestamp() < retry["retry_at"]:
            return DirectorRelayLimitReached(DIRECTOR_RELAY_EXPIRED)
        if confirm_director_copy(batch.receipt, retry):
            return RepeatAccepted(ONCE_ACCEPTED)
    return once_relay_status(batch.receipt, require_readable=True, director=(session, owner, state),
                             director_kind=director_kind, completion=completion)


def queue_director_batch(mailbox: StaffClaudeRecipient, batch: review_hold.ReservedMessageBatch,
                         row: staff.StaffRow, session: str) -> Result:
    started = now()
    address = stable_mailbox_key(mailbox)
    message = Message(address, "send.py", "Grouped messages", review_hold.director_batch_text(batch.messages),
                      batch.receipt, sent_header=sent_line(started), once_per_key=True, review_batch=True, arrival_sources=batch.messages)
    with delivery_turn(message, once=True) as acquired:
        if not acquired:
            return DirectorBatchLockBusy("retry", "the group has a delivery in progress")
        prior = director_batch_receipt(batch, session, row.id, director_kind=row.kind)
        if isinstance(prior, RepeatAccepted):
            return Result("skipped", ONCE_ACCEPTED)
        if isinstance(prior, RepeatPending):
            return Result("pending", prior.reason)
        if isinstance(prior, DirectorBatchUndeliverable):
            return prior
        if staff.authority_snapshot().by_id(row.id) != row:
            return Result("retry", "the director changed during group release")
        reason = f"the group is queued for {address}"
        # The group is kept like a message after a busy lock: the next unlock for the director sends it.
        review_hold.mark_kept(row.id)
        enqueue(message, reason, started, mailbox=mailbox, director_group=True, kept_after_busy=True)
        receipt = director_batch_receipt(batch, session, row.id, director_kind=row.kind)
        if isinstance(receipt, RepeatAccepted):
            return Result("queued", reason, receiver=address)
        if isinstance(receipt, DirectorBatchUndeliverable):
            return receipt
        return Result("retry", "the group queue has no acceptance receipt")


def delivery_copy_limit() -> int:
    return conf.read("send").whole("delivery_copy_limit")


def delivery_copies(keys: list[str], recipient: str) -> int:
    states = read_key_states(require_readable=True)
    return max(states.get(key, {"last": {}}).get("delivery_copies", {}).get(recipient, 0) for key in keys)


def record_copy(keys: list[str], recipient: str, *, proof: RelayTranscriptReceipt | None = None) -> int:
    """The mailbox or group lock excludes another release during submission."""
    with key_states(require_readable=True) as states:
        counts = [states.setdefault(key, {"last": {}}).setdefault("delivery_copies", {}) for key in keys]
        if proof is not None:
            states[keys[0]].setdefault("kept_receipts", []).append(proof)
        for record in counts:
            record[recipient] = record.get(recipient, 0) + 1
        return max(record[recipient] for record in counts)


def deliver_director_batch(mailbox: ConversationRecipient, receipt: str, text: str,
                           target: DirectorGroupRelay) -> Result:
    timeout = operation_deadline.remaining(delivery_timeout())
    limit = delivery_copy_limit()
    recipient = mailbox.address
    if isinstance(target.owner, FixedStaffLookup):
        recipient = staff_queue_key(target.owner.to)
    elif isinstance(target.owner, RetiredDirector):
        recipient = staff_queue_key(target.owner.staff_id)
    copies = delivery_copies([receipt], recipient)
    if copies >= limit:
        return DeliveryLimitReached("kept", "The director group reached its delivery limit.")
    options = Options(RosterLookup(mailbox.address), "send.py", "Grouped messages", receipt, None,
                      LocalThenPeer(), timeout, "note", NoUserRecipient(), text,
                      None, once_per_key=True, review_delivery=True, director_release=target,
                      sender_origin=BatchSender(), prior_copies=copies)
    with operation_deadline.within(time.monotonic() + timeout):
        result = send(options)
        if isinstance(result, UncertainRelayDelivery) and record_copy([receipt], recipient) >= limit:
            retry = read_key_states(require_readable=True).get(receipt, {"last": {}}).get("director_retry")
            if retry and confirm_director_copy(receipt, retry):
                return Result("skipped", ONCE_ACCEPTED)
            return DeliveryLimitReached("kept", result.detail)
        return result


def director_conversation_matches(owner: DirectorRelayOwner, conversation: str,
                                  membership: staff.StaffSnapshot) -> bool:
    current = membership.by_current_session(conversation)
    if isinstance(owner, FixedStaffLookup):
        return (current is not None and current.id == owner.to and current.kind == owner.kind
                and not current.awaits_legacy_removal)
    if isinstance(owner, RetiredDirector) and membership.by_id(owner.staff_id) is not None:
        return False
    return current is None


def director_generation_ended(generation: review_hold.DirectorBatchGeneration) -> bool:
    observed = process_start.process_start(generation.pid)
    return (isinstance(observed, (process_start.Gone, process_start.Zombie))
            or isinstance(observed, process_start.Started) and observed.start != generation.started)


def director_notice_recipients(messages: tuple[review_hold.ReviewMessage, ...], membership: staff.StaffSnapshot
                               ) -> tuple[list[staff.StaffId], bool]:
    notices: set[staff.StaffId] = set()
    complete = True
    for message in messages:
        if isinstance(message, review_hold.DirectorReviewMessage):
            notices.add(message.sender_staff_id)
            continue
        try:
            stamp = read_sender_stamp(message.native_id)
        except ValueError:
            complete = False
            continue
        identity = (stamp.session_id if isinstance(stamp, ClaudeSender) else
                    stamp.thread_id if isinstance(stamp, CodexSender) else "")
        row = membership.by_id(staff.StaffId(identity))
        if row is not None and row.current_session == identity and row.name == message.sender:
            notices.add(row.id)
        else:
            complete = False
    return sorted(notices), complete


# These notices already have a handoff to another reader, or have no other reader.
READER_NOTICES = ("group-delay:", *(f"missing-recipient:{role}:" for role in
                                    ("alternate", "director", "owner", "pending", "recover")))


def is_delivery_notice(key: str) -> bool:
    return key.startswith(("group-delay:", "missing-recipient:"))


def mark_notices_delivered_locked(received: Iterable[QueuedMessage]) -> None:
    """Save the proof that a reader received each notice. Call this before the notice leaves the queue."""
    keys = [key for item in received if (key := item["key"]) and not window_notice(item)
            and key.startswith(("missing-recipient:owner:", "missing-recipient:alternate:"))]
    if keys:
        states = read_key_states(require_readable=True)
        for key in keys:
            states.setdefault(key, {"last": {}})["notice_delivered"] = True
        write_key_states(states)


def report_overdue_messages(key: review_hold.BatchRecipientKey) -> None:
    """Keep the group and use a separate receipt for each late message."""
    try:
        state, messages = review_hold.overdue_messages(key, now().timestamp())
        owner = state.director_owner
        # No resume can release a pause transfer for a removed reader.
        late = tuple(item for transfer in state.paused for item in transfer.messages
                     if 0 < item.notice_at <= now().timestamp())
        if not messages and not late:
            return
        membership = staff.authority_snapshot()
        missing = False
        unconfirmed: set[int] = set()
        if key.value.startswith(review_hold.DIRECTOR_BATCH_PREFIX):
            row = (membership.by_current_session(key.value.removeprefix(review_hold.DIRECTOR_BATCH_PREFIX))
                   if isinstance(owner, review_hold.NoDirectorBatchOwner) else membership.by_id(owner))
        else:
            row = membership.by_id(staff.StaffId(key.value))
            missing = (row is None and membership.completeness is staff.StaffCompleteness.COMPLETE
                       and membership.by_current_session(key.value) is None
                       and state.wait is not review_hold.BatchWait.DIRECTOR)
        if state.committed:
            states = read_key_states(require_readable=True)
            unconfirmed = {id(item) for group in (*state.reservations, *state.paused)
                           if not accepted_in_state(states, group.receipt) for item in group.messages}
            if missing:
                messages = (*messages, *late)
        receiver = row.name if row else key.value
    except (OSError, ValueError, staff.StaffRefused):
        return
    waiting = {id(item) for item in state.messages}
    paused = {id(item) for item in late}
    for message in messages:
        operation_deadline.check()
        notice = is_delivery_notice(message.key)
        recipients, _ = director_notice_recipients((message,), membership)
        recipients = [identity for identity in recipients if membership.by_id(identity) is not None]
        started = missing and id(message) in unconfirmed
        result = message.key.startswith(("detached-run:", "worker-completion:", "kept-handoff:"))
        removed = missing and (started and id(message) in paused or not result and (
            id(message) in waiting and (notice or bool(message.message_id)) or started and (notice or not recipients)))
        if (notice or id(message) in paused) and not removed:
            continue
        if (not recipients and row and message.message_id and message.native_id == "unavailable"
                and message.key.startswith(("review:", "list-follower:", "builds-kill:"))):
            notices = read_key_states().get(message.key, {"last": {}}).get("review_notices", {})
            notice_id = notices.get(row.id) or notices.get(staff_queue_key(row.id)) or message.message_id
            entry: KeyedMessage = {"time": now().isoformat(), "turn_order": 0, "to": staff_queue_key(row.id),
                "from": message.sender, "key": message.key, "summary": "", "text": message.text,
                "reason": "The retry deadline passed.", "review_notice": notice_id}
            with suppress(OSError, ValueError, RecipientResolutionFailed, staff.StaffRefused):
                _ = review_alert(row, entry, 0)
            continue
        shown_sender = ""
        if removed:
            shown_sender = message.sender or "unknown sender"
        text = message.text
        receipt = message.message_id or hashlib.sha256(
            f"{key.value}:{message.native_id}:{message.sent}:{message.text}".encode()).hexdigest()
        if (removed and notice or not recipients and membership.completeness is staff.StaffCompleteness.COMPLETE
                and (id(message) in waiting or id(message) in unconfirmed)):
            try:
                # A group cannot give a member the late notice about that same group.
                recipients = [notice_reader(membership, staff_queue_key(row.id) if row else key.value)[0].id]
                if not removed and once_accepted(f"group-delay:{receipt}"):
                    continue
            except (OSError, ValueError, staff.StaffRefused):
                continue
            if not removed:
                text = f"From {message.sender or 'unknown sender'}: {text}"
                # If the reader leaves later, the holder still gets that notice under the receipt alone.
                receipt += ":no-sender"
        for identity in recipients:
            with suppress(OSError, ValueError, RecipientResolutionFailed, staff.StaffRefused):
                send_delay_notice(staff_queue_key(identity), receiver, text, f"group-delay:{receipt}",
                                  shown_sender=shown_sender, unconfirmed=started, whole=notice)


def delay_notice_attempted(state: KeyState) -> bool:
    return bool(state.get("delay_notice_attempted") or state.get("once_accepted") or state.get("once_confirmed"))


def delay_notice_body(receiver: str, text: str, succeeded: bool, *, shown_sender: str = "",
                      message_id: str = "", unconfirmed: bool = False, whole: bool = False) -> str:
    preview = " ".join(text.split()) if whole else " ".join(text.split()[:10])[:120]
    if shown_sender:
        result = "has no delivery receipt" if unconfirmed else "was not delivered"
        return (f"A removed staff member ({receiver}) missed {message_id}. Contact the owner of the work. "
                f"“{preview}” The recipient has no staff record. The message from {shown_sender} {result}. "
                "It stays saved. The worker will send it if the recipient returns.")
    status = (f"The retry succeeded for {receiver}." if succeeded else
              f"Delivery to {receiver} missed the release time. The message entered recovery.")
    return f"{status} It starts with “{preview}”."


def send_delay_notice(address: str, receiver: str, text: str, key: str, *, succeeded: bool | None = None,
                      shown_sender: str = "", unconfirmed: bool = False, whole: bool = False) -> None:
    timeout = operation_deadline.remaining(delivery_timeout())
    if succeeded is None:
        states = read_key_states(require_readable=True)
        if key in states and delay_notice_attempted(states[key]):
            return
    body = delay_notice_body(receiver, text, bool(succeeded), shown_sender=shown_sender,
                             message_id=key.removeprefix("group-delay:"), unconfirmed=unconfirmed, whole=whole)
    if succeeded is None and not shown_sender:
        # The repeat guard holds the third notice with the same text.
        body += f" Message ID: {key.removeprefix('group-delay:').partition(':')[0]}."
    summary = ("Recipient has no staff record" if shown_sender else
               "Delivery retry succeeded" if succeeded else "Grouped message delivery failed")
    result = send(Options(RosterLookup(address), "send.py", summary,
                     key, None, LocalThenPeer(), timeout, "note", NoUserRecipient(),
                     body, None, once_per_key=True))
    if succeeded is None and not shown_sender:
        # A busy lock can stop the send before delivery. Only a completed attempt counts.
        if result.outcome in ("failed", "refused"):
            # No mailbox has this notice. Its address can be an ended conversation.
            result = keep_for_reader(address, "send.py", body, result.detail, key, staff.authority_snapshot(),
                                     context=OrdinaryMessage.ORDINARY)
        if result.outcome in ("retry", "pending"):
            raise OSError(result.detail)
        with key_states(require_readable=True) as saved:
            saved.setdefault(key, {"last": {}})["delay_notice_attempted"] = True
        return
    if result.outcome not in ("sent", "queued", "kept") and not (
            result.outcome == "skipped" and is_once_accepted_skip(result.detail)):
        operation_deadline.check()
        raise (TimeoutError if result.outcome in ("retry", "pending") else OSError)(result.detail)
    record_once(key)


def report_undeliverable_director_batch(batch: review_hold.ReservedMessageBatch, path: Path, reason: str,
                                       recipients: list[staff.StaffId]) -> bool:
    complete = True
    notice_error: OSError | ValueError | RecipientResolutionFailed | staff.StaffRefused | None = None
    for identity in recipients:
        address = staff_queue_key(identity)
        notice_key = f"{batch.receipt}:undeliverable:{address}"
        body = f"Your grouped message is undeliverable. {reason} The saved group is in {path}."
        try:
            result = send(Options(RosterLookup(address), "send.py", "Undeliverable grouped message", notice_key, None,
                                  LocalThenPeer(), delivery_timeout(), "note", NoUserRecipient(), body, None,
                                  once_per_key=True))
        except (OSError, ValueError, RecipientResolutionFailed, staff.StaffRefused) as error:
            notice_error = notice_error or error
            continue
        if result.outcome not in ("sent", "queued", "kept") and not (
                result.outcome == "skipped" and is_once_accepted_skip(result.detail)):
            complete = False
    if notice_error is not None:
        raise notice_error
    return complete


def remove_undeliverable_director_queue(session: str, owner: staff.StaffId | review_hold.NoDirectorBatchOwner,
                                       receipt: str) -> None:
    with key_states(require_readable=True) as states:
        queues = director_batch_queues(session, owner, receipt)
        for path, rows in queues.items():
            _rewrite_queue(path, [row for row in rows if not is_director_queue_entry(row, receipt)])
        if queues:
            sync_folder(STATE / "queue")
        state = states.get(receipt)
        if state is not None:
            _ = state.pop("once_accepted", None)
            _ = state.pop("once_confirmed", None)


def director_fallback_receipt(message: review_hold.ReviewMessage) -> str:
    return DIRECTOR_FALLBACK_PREFIX + message.message_id


def undelivered_director_messages(batch: review_hold.ReservedMessageBatch, session: str,
                                  owner: staff.StaffId | review_hold.NoDirectorBatchOwner
                                  ) -> tuple[review_hold.ReviewMessage, ...]:
    keys = tuple(director_fallback_receipt(message) for message in batch.messages)
    snapshot = read_key_states(require_readable=True)
    receipts: dict[tuple[str, str], tuple[PendingDelivery, RelayAcceptanceUnconfirmed]] = {}
    for key in keys:
        state = snapshot.get(key, {"last": {}})
        if state.get("once_accepted"):
            continue
        for recipient, attempt in pending_deliveries(state).items():
            claim = attempt.get("postmaster")
            if claim is not None and claim["stage"] == "relay-unconfirmed" and "transcript_receipt" in claim:
                receipts[key, recipient] = (attempt, claim)
    scans: dict[tuple[str, str], tuple[bool, dict[str, RelayTranscriptCursor]]] = {}
    if receipts:
        with operation_deadline.within(time.monotonic() + delivery_timeout()):
            for target, (_, claim) in receipts.items():
                receipt = claim.get("transcript_receipt")
                if receipt is None:
                    continue
                offsets = dict(claim.get("transcript_offsets", {}))
                found = scan_fallback_transcripts(receipt, offsets)
                scans[target] = (found, offsets)
    with key_states(require_readable=True) as states:
        for (key, address), (found, offsets) in scans.items():
            state = states.get(key, {"last": {}})
            attempt = pending_deliveries(state).get(address)
            if attempt is None or attempt != receipts[key, address][0]:
                continue
            claim = attempt.get("postmaster")
            if claim is None or claim["stage"] != "relay-unconfirmed":
                continue
            if found:
                _ = postmaster_claim(states, key, address, director_batch=True, director_receipt_found=True)
            elif offsets:
                claim["transcript_offsets"] = offsets
        try:
            return director_messages_without_fallback_receipts(batch, keys, session, owner, states)
        except DirectorFallbackUnconfirmed as error:
            blocked = error
    raise blocked


def director_messages_without_fallback_receipts(batch: review_hold.ReservedMessageBatch, keys: tuple[str, ...],
                                                session: str, owner: staff.StaffId | review_hold.NoDirectorBatchOwner,
                                                states: KeyStates) -> tuple[review_hold.ReviewMessage, ...]:
    remaining: list[review_hold.ReviewMessage] = []
    for key, message in zip(keys, batch.messages, strict=True):
        state = states.get(key, {"last": {}})
        if state.get("once_accepted"):
            continue
        pending = pending_deliveries(state)
        if pending and director_batch_queues(session, owner, key):
            sync_folder(STATE / "queue")
            state["once_accepted"] = True
            continue
        for recipient in pending:
            proof = postmaster_claim(states, key, recipient, director_batch=True)
            if isinstance(proof, RepeatAccepted):
                break
            if isinstance(proof, RepeatPending):
                raise DirectorFallbackUnconfirmed(proof.reason)
        else:
            if state.get("once_delivery_interrupted"):
                raise DirectorFallbackUnconfirmed("the earlier fallback delivery was interrupted")
            remaining.append(message)
    return tuple(remaining)


def route_director_batch(session: str, batch: review_hold.ReservedMessageBatch,
                         generation: review_hold.DirectorBatchGeneration | review_hold.NoDirectorBatchGeneration,
                         owner: staff.StaffId | review_hold.NoDirectorBatchOwner, row: staff.StaffRow | None,
                         membership: staff.StaffSnapshot, *, stopped: bool) -> Result:
    if row is not None and not isinstance(owner, review_hold.NoDirectorBatchOwner):
        mailbox = ConversationRecipient(machine(), str(row.current_session))
        staff_mailbox = StaffClaudeRecipient(row.id, mailbox)
        if stopped:
            return queue_director_batch(staff_mailbox, batch, row, session)
        if row.current_session != session or isinstance(generation, review_hold.NoDirectorBatchGeneration):
            live = sessions.session_liveness(mailbox.conversation)
            if isinstance(live, sessions.SessionLivenessUnknown):
                return Result("retry", live.reason)
            if isinstance(live, sessions.SessionNotLive):
                return queue_director_batch(staff_mailbox, batch, row, session)
            if not isinstance(live.started, str):
                return Result("retry", "the director's process lifetime is unknown")
            generation = review_hold.DirectorBatchGeneration(live.pid, live.started)
        target = DirectorGroupRelay(generation, FixedStaffLookup(row.id, row.kind))
        result = deliver_director_batch(mailbox, batch.receipt, review_hold.director_batch_text(batch.messages), target)
        if isinstance(result, (DirectorGenerationUnavailable, ConfirmedSocketMiss)):
            return queue_director_batch(staff_mailbox, batch, row, session)
        return result

    if isinstance(generation, review_hold.NoDirectorBatchGeneration):
        if not isinstance(owner, review_hold.NoDirectorBatchOwner) and not stopped:
            live = sessions.session_liveness(session)
            if isinstance(live, sessions.SessionLivenessUnknown):
                return Result("retry", live.reason)
            if isinstance(live, sessions.LiveSessionProcess):
                return Result("retry", "the retired director's process lifetime is unknown")
        return DirectorBatchUndeliverable("failed", "The group has no verified director or original process.")
    if director_generation_ended(generation):
        return DirectorBatchUndeliverable("failed", "The original director process has exited.")
    binding: DirectorRelayOwner = (
        FixedStaffLookup(row.id, row.kind) if row is not None else
        owner if isinstance(owner, review_hold.NoDirectorBatchOwner) else RetiredDirector(owner))
    if not director_conversation_matches(binding, session, membership):
        if isinstance(binding, RetiredDirector):
            return DirectorGenerationUnavailable("failed", "the retired director no longer owns the original conversation")
        return Result("retry", "the original conversation's staff ownership changed")
    mailbox = ConversationRecipient(machine(), session)
    return deliver_director_batch(mailbox, batch.receipt, review_hold.director_batch_text(batch.messages),
                                  DirectorGroupRelay(generation, binding))


def deliver_to_retirement_supervisor(row: staff.StaffRow, receipt: str, text: str) -> Result:
    if review_hold.continuation_accepted(receipt, STATE):
        return Result("skipped", ONCE_ACCEPTED)
    prior = once_relay_status(receipt, require_readable=True, director_batch=True)
    if isinstance(prior, RepeatAccepted):
        return Result("skipped", ONCE_ACCEPTED)
    if isinstance(prior, RepeatPending):
        return Result("pending", prior.reason)
    membership = staff.authority_snapshot()
    seen = {row.id}
    parent = membership.parent_of(row)
    while parent is not None and parent.id not in seen:
        seen.add(parent.id)
        if base_kind(parent.kind) in ("showrunner", "unit") and not parent.awaits_legacy_removal:
            conversation = str(parent.current_session)
            live = sessions.session_liveness(conversation)
            if isinstance(live, sessions.SessionLivenessUnknown):
                return Result("retry", live.reason)
            if isinstance(live, sessions.LiveSessionProcess):
                if not isinstance(live.started, str):
                    return Result("retry", "the supervisor's process lifetime is unknown")
                target = DirectorGroupRelay(review_hold.DirectorBatchGeneration(live.pid, live.started),
                                            FixedStaffLookup(parent.id, parent.kind))
                result = deliver_director_batch(ConversationRecipient(machine(), conversation), receipt, text, target)
                if not isinstance(result, (ConfirmedSocketMiss, DirectorGenerationUnavailable)):
                    return result
        parent = membership.parent_of(parent)
    return Result("retry", "no supervisor has a live socket for the retired director's group")


def release_retired_director_groups(row: staff.StaffRow) -> None:
    """Move unread groups after staff removal, before retirement drops its journal."""
    current = str(row.current_session)
    path = queue_path(staff_queue_key(row.id))
    scan = review_hold.scan_director_batches()
    conversations = scan.conversations_for(row.id, current)
    if not (conversations or scan.unreadable or scan.directory_error is not None or path.exists()):
        return
    review_hold.arm_director_group_retry()
    with review_hold.try_director_release_locks(), review_hold.pause_lock(row.id, timeout=0):
        scan = review_hold.scan_director_batches()
        scan.require_complete()
        if staff.authority_snapshot().by_id(row.id) is not None:
            raise ValueError("the director has not retired")
        for receipt, message in retired_director_mailbox(row.id):
            result = deliver_to_retirement_supervisor(row, f"retired-director:{row.id}:{receipt}", message["text"])
            if result.outcome != "sent" and not (result.outcome == "skipped" and is_once_accepted_skip(result.detail)):
                raise OSError(result.detail)
            with locked():
                record_once_locked((receipt,), require_readable=True)
                _rewrite_queue(path, [saved for saved in _read_queue_rows(path)
                                      if not is_director_queue_entry(saved, receipt)])
                sync_folder(path.parent)
        for session in scan.conversations_for(row.id, current):
            result = release_director_batch(session, force=True, retired=row, schedule=False)
            if result.outcome not in ("sent", "skipped"):
                raise OSError(result.detail)
        if retired_director_groups_pending(row.id, current):
            raise OSError("the retired director still has saved groups")


def retired_director_mailbox(identity: staff.StaffId) -> list[tuple[str, QueuedMessage]]:
    path = queue_path(staff_queue_key(identity))
    with locked():
        queued = _read_queue_rows(path)
    groups: list[tuple[str, QueuedMessage]] = []
    for entry in queued:
        if isinstance(entry, QueueRowNeedsInspection):
            raise DirectorBatchQueueUnreadable(f"could not read group queue {path}")
        receipt = entry.message["key"]
        if (receipt is not None and receipt.startswith("producer-batch:") and queued_once(entry.message)
                and entry.message["from"] == "send.py" and entry.message["summary"] == "Grouped messages"
                and entry.message.get("review_batch")):
            groups.append((receipt, entry.message))
    return groups


def retired_director_groups_pending(identity: staff.StaffId, current: str = "") -> bool:
    scan = review_hold.scan_director_batches()
    scan.require_complete()
    return bool(scan.conversations_for(identity, current) or retired_director_mailbox(identity))


def save_director_receipt(error: DirectorReceiptBusy) -> None:
    """Save the accepted group as a normal delivery does. If the lock stays busy, the claim remains."""
    with suppress(TimeoutError), key_states() as states:
        record_once_locked((error.key,), states=states)
        state = states[error.key]
        for address, pending in pending_deliveries(state).items():
            claim = pending.get("postmaster")
            if claim is not None and _owns_attempt(claim):
                state["last"][address] = pending["started"]
                _ = state.get("pending", {}).pop(address, None)
    message = error.message
    attempt = message.claude_attempt
    if isinstance(attempt, ClaudeDeliveryAttempt) and not isinstance(attempt.recipient, RelayProcessRecipient):
        message = replace(message, to=conversation_recipient(attempt.recipient).address)
    log(message, Result("sent", "The relay accepted the group before the message lock became busy."), now())


# retry_busy_message_state sets this value while it repeats a release.
_repeats_busy_release: ContextVar[bool] = ContextVar("repeats_busy_release", default=False)


def release_director_batch(session: str, *, force: bool = False, stopped: bool = False,
                           retired: staff.StaffRow | None = None, schedule: bool = True,
                           wait_for_message_state: bool = True) -> Result:
    """Release the group to the director's current conversation."""
    review_hold.prepare_message_keys(STATE, now())
    try:
        schedule = schedule and not stopped
        key = review_hold.BatchRecipientKey.director(session)
        released = Result("skipped", "no director messages are due")
        blocked: Result | None = None
        attempted: set[str] = set()
        if not key.state_path.exists():
            return released
        with (review_hold.try_director_release_locks(wait_for_message_state=wait_for_message_state and not stopped),
              ExitStack() as locks, ExitStack() as completion):
            operation_deadline.check()
            review_hold.scan_director_batches().require_complete()
            if wait_for_message_state and not stopped:
                # Wait before either conversation lock. Each wait under those locks is short.
                with locked():
                    pass
            caller_deadline = worker_lifecycle.effective_deadline()
            membership = staff.authority_snapshot()
            owner = review_hold.director_batch_owner(key)
            if retired is not None:
                if membership.by_id(retired.id) is not None:
                    return Result("retry", "the director has not retired")
                if isinstance(owner, review_hold.NoDirectorBatchOwner):
                    owner = retired.id
                elif owner != retired.id:
                    return Result("retry", "the group belongs to another director")
            row = (membership.by_current_session(session) if isinstance(owner, review_hold.NoDirectorBatchOwner)
                   else membership.by_id(owner))
            if row is None and retired is None and owner in membership.retirement_cleanup:
                return Result("retry", "retirement must recover the director's saved groups")
            if row is not None:
                if row.kind not in ("unit", "showrunner") or row.awaits_legacy_removal:
                    return Result("retry", "the director who owns the group is uncertain")
                _ = locks.enter_context(review_hold.director_release_lock(row.id, key, wake_on_unlock=not stopped))
                membership = staff.authority_snapshot()
                current = membership.by_id(row.id)
                if current is None or current.kind != row.kind or current.awaits_legacy_removal:
                    return Result("retry", "the director changed during group release")
                row = current
            _ = locks.enter_context(review_hold.director_release_lock(staff.StaffId(key.value), key,
                                                                      wake_on_unlock=not stopped))
            at = now().timestamp()
            hold = review_hold.director_pause(row, directory=STATE) if row is not None else review_hold.NoDirectorPause()
            can_transfer = not stopped and isinstance(hold, review_hold.DirectorPauseHold)
            release_all = stopped or isinstance(hold, review_hold.DirectorPauseHold)
            review_hold.record_resumed_producer_batches(key, at, STATE, schedule=schedule)
            pending = row.resume_pending if row is not None else staff.NoPendingResume()
            while True:
                completion.close()
                if blocked is not None and time.monotonic() >= caller_deadline:
                    return blocked
                operation_deadline.check()
                if review_hold.recover_batch_pause_transfer(
                        key, hold, at, STATE, pending_resume=pending.key if isinstance(pending, staff.ResumePending) else ""):
                    return Result("pending", "the group is in a pending pause follow-up")
                batch = review_hold.reserve_producer_batch(
                    key, now().timestamp(),
                    force=(force and blocked is None) or release_all,
                    schedule=schedule, attempted=attempted)
                if isinstance(batch, review_hold.NoReservedMessageBatch):
                    return blocked or released
                attempted.add(batch.receipt)
                archive = key.state_path.with_suffix(".undeliverable") / file_name(batch.receipt)
                archived = director_archive_for_release(archive, batch)
                if isinstance(archived, Result):
                    blocked = blocked or archived
                    continue
                if archived is None:
                    prior = director_batch_receipt(batch, session, owner,
                                                   director_kind=row.kind if row is not None else None,
                                                   completion=completion)
                    if isinstance(prior, DirectorRelayLimitReached):
                        blocked = blocked or Result("kept", prior.reason)
                        continue
                    if isinstance(prior, RepeatPending):
                        blocked = blocked or Result("pending", prior.reason)
                        continue
                    try:
                        remaining = replace(batch, messages=undelivered_director_messages(batch, session, owner))
                    except DirectorFallbackUnconfirmed as error:
                        blocked = blocked or Result("pending", str(error))
                        continue
                else:
                    remaining = replace(batch, messages=archived.messages)
                    prior = (DeliveryLimitReached("kept", archived.reason) if archived.relay_limit_reached
                             else DirectorBatchUndeliverable("failed", archived.reason))
                transferred = False
                if isinstance(prior, (DirectorBatchUndeliverable, DeliveryLimitReached)):
                    result = prior
                elif isinstance(prior, RepeatAccepted) or not remaining.messages:
                    result = Result("skipped", ONCE_ACCEPTED)
                elif batch.scan_started is not None:
                    # Only receipt checks can follow the final copy, even if the director moves.
                    result = DeliveryLimitReached("kept", DIRECTOR_RELAY_EXPIRED)
                else:
                    completion.close()
                    generation = review_hold.director_batch_generation(key)
                    if row is not None:
                        membership = staff.authority_snapshot()
                        current = membership.by_id(row.id)
                        if current is None or current.kind != row.kind or current.awaits_legacy_removal:
                            return Result("retry", "the director changed during group release")
                        row = current
                    if can_transfer:
                        transferred = not isinstance(owner, review_hold.NoDirectorBatchOwner)
                        if not transferred and isinstance(generation, review_hold.DirectorBatchGeneration):
                            live = sessions.session_liveness(session)
                            if isinstance(live, sessions.SessionLivenessUnknown):
                                return Result("retry", live.reason)
                            transferred = (isinstance(live, sessions.LiveSessionProcess)
                                           and (live.pid, live.started) == (generation.pid, generation.started))
                    if transferred:
                        assert isinstance(hold, review_hold.DirectorPauseHold)
                        review_hold.transfer_batch_to_pause(key, remaining, hold, at)
                        result = PauseHandoff("kept", f"the group is held in {hold.path}")
                    else:
                        result = route_director_batch(session, remaining, generation, owner, row, membership, stopped=stopped)
                        if isinstance(retired, staff.StaffRow) and isinstance(result, (
                                ConfirmedSocketMiss, DirectorGenerationUnavailable, DirectorBatchUndeliverable)):
                            result = deliver_to_retirement_supervisor(
                                retired, batch.receipt, review_hold.director_batch_text(remaining.messages))
                if isinstance(result, DeliveryLimitReached):
                    checked_at = now().timestamp()
                    limit = conf.read("send").value("receipt_scan_max_seconds", conf.positive_whole, default=300)
                    expired = batch.scan_started is not None and checked_at >= batch.scan_started + limit
                    settlement = (review_hold.BatchSettlement.UNCERTAIN if expired or archived is not None or not schedule
                                  else review_hold.BatchSettlement.INCOMPLETE)
                    review_hold.settle_producer_batch(key, batch, checked_at, settlement, schedule=schedule)
                    released = result
                    continue
                if isinstance(result, DirectorBatchUndeliverable):
                    heading = f"Group {batch.id} is undeliverable."
                    reason = result.detail if result.detail.startswith(heading) else f"{heading} {result.detail}"
                    recipients, recipients_complete = director_notice_recipients(remaining.messages, membership)
                    if archived is None:
                        write_atomic(archive, json.dumps({"reason": reason, **asdict(remaining)}), new_file_mode=0o600)
                    sync_folder(archive.parent)
                    report = f"{reason} The undeliverable group is saved in {archive}."
                    with suppress(OSError):
                        append_record(STATE / "log.jsonl", {
                            "time": now().isoformat(), "machine": machine(), "from": "send.py", "to": f"session:{session}",
                            "key": batch.receipt, "summary": heading, "text": "", "outcome": "kept", "detail": report,
                        }, durable=True)
                        sync_folder(STATE)
                    with suppress(OSError, ValueError):
                        print(report, file=sys.stderr)
                    remove_undeliverable_director_queue(session, owner, batch.receipt)
                    notice_complete = report_undeliverable_director_batch(remaining, archive, result.detail, recipients)
                    if notice_complete and recipients_complete:
                        review_hold.settle_producer_batch(key, batch, now().timestamp(),
                            review_hold.BatchSettlement.UNDELIVERABLE, schedule=schedule)
                    blocked = blocked or DirectorBatchUndeliverable("failed", report)
                    continue
                if isinstance(result, (UncertainRelayDelivery, RelayTransportFailure)):
                    blocked = blocked or Result("kept", result.detail)
                    continue
                if not transferred and result.outcome not in ("sent", "queued") and not (
                            result.outcome == "skipped" and is_once_accepted_skip(result.detail)):
                    blocked = blocked or (Result("failed", result.detail)
                                          if result.outcome in ("kept", "skipped", "replaced") else result)
                    if time.monotonic() >= caller_deadline:
                        return blocked
                    continue
                if not transferred:
                    fallback = f"session:{row.current_session if row is not None else session}"
                    record_released_acceptances(remaining.messages, fallback, now().timestamp())
                review_hold.settle_producer_batch(key, batch, now().timestamp(), review_hold.BatchSettlement.ACCEPTED,
                                                 schedule=schedule)
                if released.outcome != "queued":
                    released = result
                completion.close()
                if isinstance(prior, RepeatAccepted) and time.monotonic() >= caller_deadline:
                    return blocked or released
    except (staff.StaffUnreadable, DirectorBatchQueueUnreadable, review_hold.DirectorBatchScanIncomplete) as error:
        return Result("retry", str(error))
    except review_hold.DirectorReleaseLockBusy as error:
        if isinstance(error, DirectorReceiptBusy):
            # Save acceptance before the next reservation check. The wait is short if the caller still holds a conversation lock.
            with review_hold.try_director_release_locks(wait_for_message_state=wait_for_message_state and not stopped):
                save_director_receipt(error)
        # A deadline does not replace the busy result. The next release reports the other messages.
        # The first attempt reports the late messages before the repeats.
        if not _repeats_busy_release.get():
            with suppress(TimeoutError), review_hold.try_director_release_locks():
                report_overdue_messages(review_hold.BatchRecipientKey.director(session))
        return busy_release(error)
    except OSError as error:
        if isinstance(error, (TimeoutError, ConnectionError, BlockingIOError)) or _transient_socket_error(str(error)):
            return Result("kept", str(error))
        return Result("failed", str(error))
    except (ValueError, TypeError, KeyError, AttributeError, staff.StaffRefused) as error:
        return Result("failed", str(error))


def director_group_sessions(session: str, *, timer: bool = False) -> tuple[str, ...]:
    scan = review_hold.scan_director_batches()
    scan.require_complete()
    if not scan.groups:
        return (session,)
    membership = staff.authority_snapshot()
    owner = scan.groups.get(session) if timer else None
    row = (membership.by_current_session(session) if owner is None or isinstance(owner, review_hold.NoDirectorBatchOwner)
           else membership.by_id(owner))
    if row is None or base_kind(row.kind) not in ("unit", "showrunner") or row.awaits_legacy_removal:
        return (session,) if timer else ()
    conversations = scan.conversations_for(row.id, session)
    return conversations if session in conversations else (*conversations, session)


def release_due_director_batches(session: str, *, timer: bool = False) -> Result:
    try:
        return release_director_conversations(director_group_sessions(session, timer=timer))
    except (OSError, ValueError, staff.StaffRefused) as error:
        return Result("retry", str(error))


def release_director_conversations(conversations: tuple[str, ...], *, schedule: bool = True) -> Result:
    result = Result("skipped", "no director messages are due")
    blocked: Result | None = None
    for conversation in conversations:
        if isinstance(blocked, DirectorBatchLockBusy) and time.monotonic() >= worker_lifecycle.effective_deadline():
            # The caller needs the busy result to report the late messages.
            return blocked
        operation_deadline.check()
        attempt = release_director_batch(conversation, schedule=schedule)
        if not schedule and isinstance(attempt, BatchMessageStateBusy):
            attempt = retry_busy_message_state(review_hold.BatchRecipientKey.director(conversation), attempt, scan=True)
        if isinstance(attempt, DirectorBatchLockBusy) or attempt.outcome not in ("sent", "queued", "kept", "skipped"):
            blocked = blocked or attempt
        elif attempt.outcome != "skipped":
            result = attempt
    return blocked or result


def recover_director_groups(row: staff.StaffRow) -> Result:
    if base_kind(row.kind) not in ("unit", "showrunner") or row.awaits_legacy_removal:
        return Result("retry", "the director who owns the group is uncertain")
    current = str(row.current_session)
    scan = review_hold.scan_director_batches()
    scan.require_complete()
    conversations = scan.conversations_for(row.id, current)
    return release_director_conversations(conversations, schedule=False)


def release_director_batch_for_lifecycle(session: str, *, stopped: bool = False) -> None:
    try:
        conversations = director_group_sessions(session) or (session,)
    except review_hold.DirectorBatchScanIncomplete as error:
        print(f"director group for {session}: {one_line(str(error))}", file=sys.stderr)
        return
    except (OSError, ValueError, staff.StaffRefused) as error:
        print(f"director group for {session}: {one_line(str(error))}", file=sys.stderr)
        conversations = (session,)
    for conversation in conversations:
        result = (release_director_batch(conversation, force=True, stopped=True)
                  if stopped else release_director_batch(conversation, force=True))
        if not isinstance(result, DirectorBatchUndeliverable) and result.outcome not in ("sent", "queued", "kept", "skipped"):
            print(f"director group for {conversation}: {one_line(result.detail)}", file=sys.stderr)


def release_legacy_review(session: str, membership: staff.StaffSnapshot, *, previous_session: str = "") -> Result:
    row = membership.session_member(session)
    if previous_session:
        previous = membership.by_current_session(previous_session)
        if row is not None and previous is not None and row.id != previous.id:
            return Result("refused", "the previous session belongs to another staff member")
        row = row or previous
    keys = review_hold.direct_review_keys(session, row, previous_session=previous_session)
    if row is None:
        keys = tuple(key for key in keys if membership.by_id(staff.StaffId(key.value)) is None)
    if not review_files_present(keys):
        return Result("skipped", "no old review messages are due")
    identity = staff.StaffId(session) if row is None else row.id
    with review_hold.pause_lock(identity):
        selection = RosterLookup(f"session:{session}") if row is None else FixedStaffLookup.for_member(row, membership)
        if row is None:
            hold = review_hold.NoDirectorPause()
        else:
            authority = staff.authority_snapshot()
            current = authority.by_id(identity)
            keys = review_keys_for_owner(keys, identity, authority)
            hold = review_hold.NoDirectorPause() if current is None else review_hold.director_pause(current, directory=STATE)
        return release_review_files(keys, selection, hold, grouped=False)


def review_keys_for_owner(keys: tuple[review_hold.BatchRecipientKey, ...], identity: staff.StaffId,
                          membership: staff.StaffSnapshot) -> tuple[review_hold.BatchRecipientKey, ...]:
    return tuple(key for key in keys if (owner := membership.by_member_reference(key.value)) is None or owner.id == identity)


def review_files_present(keys: tuple[review_hold.BatchRecipientKey, ...]) -> bool:
    for key in keys:
        try:
            with review_hold.read_and_format_review(key.state_path):
                if key.state_path.exists():
                    return True
        except review_hold.ReviewFileError:
            # The release logs the error under the file's guard.
            return True
    return False


NO_MESSAGE_BATCH_DUE = Result("skipped", "no message batch is due")


def release_review_files(keys: tuple[review_hold.BatchRecipientKey, ...], selection: RecipientSelection,
                         hold: review_hold.DirectorPauseHold | review_hold.NoDirectorPause, *,
                         grouped: bool, urgent_id: str = "", timer_unit: str = "") -> Result:
    result = NO_MESSAGE_BATCH_DUE if grouped else Result("skipped", "no old review messages are due")
    with review_hold.report_review_errors_once():
        for key in keys:
            legacy = not grouped or isinstance(key, review_hold.LegacyReviewHoldKey)
            try:
                released = release_saved_batch(key, selection, hold, legacy=legacy,
                                               urgent_id="" if legacy else urgent_id,
                                               timer_unit="" if legacy else timer_unit)
            except review_hold.ReviewFileError as error:
                if isinstance(error.__cause__, review_hold.DirectorReleaseLockBusy):
                    raise error.__cause__
                review_hold.report_review_error(error)
                continue
            if released != NO_MESSAGE_BATCH_DUE and (
                    result.outcome == "skipped" or released.outcome not in ("sent", "queued", "kept", "skipped")):
                result = released
    return result


def batch_can_merge_urgent(batch: review_hold.ReservedMessageBatch) -> bool:
    if batch.archived or batch.refused or batch.stalls or batch.scan_started is not None:
        return False
    if recover_once(batch.receipt) or not isinstance(
            once_relay_status(batch.receipt, require_readable=True), ClaimGranted):
        return False
    state = read_key_states(require_readable=True).get(batch.receipt, {"last": {}})
    return "once_remote" not in state and "producer_receipts" not in state


def queue_run_result(identity: staff.StaffId, run_id: str, text: str, *, after_stop: bool = False,
                     result_details: str = "", run_stopped: bool = False,
                     result_pass: LinkedResultPass | ResultWithoutLink = ResultWithoutLink.OUTSIDE_PASS) -> None:
    """A repeated finish must not replace a queued result or reset its retry budget."""
    address = staff_queue_key(identity)
    message = Message(address, "detached-runs", "Run result", text, "detached-run:" + run_id, once_per_key=True,
                      result_context=ResultContext(role="source", after_stop=after_stop))
    try:
        membership = staff.snapshot()
    except staff.StaffUnreadable:
        membership = staff.StaffSnapshot((), completeness=staff.StaffCompleteness.INCOMPLETE)
    enqueue(message, RUN_RESULT, now(), recipient=StableRecipient(address), membership=membership,
            kept_after_busy=True, result_pass=result_pass, result_details=result_details, after_stop=after_stop,
            run_stopped=run_stopped, result_run=_result_origin.get())
    review_hold.mark_kept(identity)


# Coalesce an immediate repeat in the same finisher. A new process always checks the queue.
_resume_requests: ContextVar[frozenset[str]] = ContextVar("resume_requests", default=frozenset())


def request_result_delivery(identity: staff.StaffId, *, timer: bool = False, run_id: str = "") -> bool:
    """Return true for an accepted request, including a callback that runs after unlock."""
    if review_hold.defer_result_wake(identity, partial(request_result_delivery, identity, timer=timer, run_id=run_id)):
        return True
    try:
        owned = review_hold.start_kept_delivery(identity, timer=True) if timer else review_hold.request_kept_delivery(identity)
    except OSError:
        owned = False
    if owned is not False:
        return owned
    if callbacks := _after_kept_turn.get():
        _ = callbacks.callback(recover_result_wake, identity, timer, run_id)
        return True
    return recover_result_wake(identity, timer, run_id)


def recover_result_wake(identity: staff.StaffId, timer: bool, run_id: str = "") -> bool:
    try:
        if retry_result_wake(identity, timer):
            return True
        reason = "no release worker or timer"
    except (OSError, ValueError, staff.StaffRefused, SystemExit) as error:
        reason = str(error)
    report_release_error(identity, f"{run_id or identity}: result queued but wake failed; result remains queued. {reason}")
    return False


def retry_result_wake(identity: staff.StaffId, timer: bool) -> bool:
    if not timer:
        with suppress(OSError):
            _ = take_kept_request(identity)
    retries: dict[staff.StaffId, float] = {}
    release_kept(identity, retries, ready=not timer)
    published = False
    if identity in retries:
        with suppress(OSError):
            if review_hold.start_kept_delivery(identity, timer=True):
                return True
        # Publish before testing the lock. The owner checks the inbox after unlock.
        request, payload = review_hold.release_request([*review_hold.kept_command(identity), "timer"])
        try:
            _ = restore_release_request(request, payload)
            published = True
        except OSError:
            if review_hold.arm_kept_timer(identity, retries[identity]):
                return True
    folder = review_hold.release_inbox()
    with (folder / "owner").open("a") as owner:
        try:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if not retries:
                return True
            return published and review_hold.wake_release_owner(folder) or review_hold.arm_kept_timer(identity, retries[identity])
        # Even an empty inbox needs the release loop's check after unlock.
        return run_release_worker(folder, owner.fileno(), recovery=retries) == 0


def request_queued_run_result(identity: staff.StaffId, run_id: str) -> None:
    """A repeated finish can wake an existing result but cannot submit another copy."""
    owner = staff_queue_key(identity)
    for entry in read_queue(queue_path(owner)):
        if (entry["reason"] != RUN_RESULT or entry["key"] != "detached-run:" + run_id
                or _saved_mailbox_key(entry) != owner or not needs_release(entry)):
            continue
        if not entry.get("kept_receipt") and entry.get("kept_id", "") in _resume_requests.get():
            _ = _resume_requests.set(_resume_requests.get().difference((required_kept_id(entry),)))
            return
        if entry.get("kept_receipt"):
            # The release worker owns this attempt. Wake it without bypassing its retry deadline.
            _ = request_result_delivery(identity, timer=True)
        else:
            _ = request_result_delivery(identity)
        return


def report_resume_failure(identity: staff.StaffId, run_id: str, reason: str, details: str) -> bool:
    """Save the first failure before the director send. Keep the worker copy active."""
    owner = staff_queue_key(identity)
    path = queue_path(owner)
    with locked():
        rows = _read_queue_rows(path)
        for index, row in enumerate(rows):
            if not isinstance(row, ReadableQueueRow):
                continue
            entry = row.message
            if (entry["key"] != "detached-run:" + run_id or entry["reason"] != RUN_RESULT
                    or entry["to"] != owner or entry.get("after_stop")):
                continue
            if "resume_failure" not in entry:
                status, _, log = (details or entry.get("result_details", "")).partition("\n")
                extra = [line for line in (status, log) if line not in entry["text"]]
                entry["resume_failure"] = "\n".join([reason, *extra])
                rows[index] = _new_queue_row(entry)
                _rewrite_queue(path, rows)
            if entry.get("result_director_accepted"):
                return True
            break
        else:
            return False
    return hand_off_kept(kept_member(identity), entry, kept_attempt_key(entry), 0) in (
        DirectorHandoff.ACCEPTED, DirectorHandoff.UNKNOWN)


_result_origin: ContextVar[str] = ContextVar("result_origin", default="")


@contextmanager
def result_origin(directory: Path) -> Generator[None]:
    """Retain the original run even when the worker has no dispatch link."""
    token = _result_origin.set(str(directory))
    try:
        yield
    finally:
        _result_origin.reset(token)


def resolve_result_owner(entry: QueuedMessage) -> None:
    from scripts.direct import progress_history
    from scripts.lib import unit_runs

    if "director_id" in entry:
        if staff_queue_key(entry["director_id"]) != entry["to"]:
            return
        del entry["director_id"]
    origin = entry.get("result_origin")
    if origin:
        directory = Path(origin)
    else:
        worker = staff.StaffId(entry["to"].removeprefix(STAFF_PREFIX))
        link = progress_history.recorded_dispatch_run(worker)
        if not isinstance(link, progress_history.RecordedDispatchRun):
            return
        directory = link.directory
        run_id = (entry["key"] or "").removeprefix("detached-run:")
        if not run_id or Path(run_id).name != run_id:
            return
        try:
            record = worker_lifecycle.read_json_object(directory / "detached_runs" / (run_id + ".json"))
        except (OSError, ValueError):
            return
        result_pass = entry.get("result_pass")
        if (record.get("staff_id") != worker or record.get("run_id") != run_id
                or result_pass and record.get("pane_dispatch_id") != result_pass):
            return
    with suppress(OSError, ValueError):
        owner = unit_runs.read_run_fields(directory).get(unit_runs.OWNER_FIELD)
        if isinstance(owner, str) and owner and staff_queue_key(staff.StaffId(owner)) != entry["to"]:
            entry["director_id"] = staff.StaffId(owner)


def handoff_context(entry: QueuedMessage) -> ResultContext:
    return ResultContext(role="handoff", after_stop=required_result_context(entry)["after_stop"])


def result_transport(entry: QueuedMessage) -> bool:
    if "result_context" in entry:
        return entry["result_context"]["role"] == "handoff"
    return result_transport_key(entry["key"] or "", entry["text"])


def result_transport_key(key: str, text: str) -> bool:
    return key.startswith(RESULT_HANDOFF) or (key.startswith("kept-handoff:kept:") and "Detached run:" in text)


def result_message(entry: QueuedMessage) -> bool:
    return "result_context" in entry or entry["reason"] == RUN_RESULT or result_transport(entry)


def worker_result_unread(entry: QueuedMessage) -> bool:
    return (entry["reason"] == RUN_RESULT and not entry.get("after_stop")
            and entry.get("worker_delivery", "unread") == "unread")


def unit_result(entry: QueuedMessage, member: KeptMember | staff.StaffRow | None) -> bool:
    """The reader is the director of its own run. A proved delivery to it closes the result."""
    return (entry["reason"] == RUN_RESULT and not entry.get("after_stop") and "result_pass" not in entry
            and isinstance(member, staff.StaffRow) and base_kind(member.kind) != "worker")


def result_proof(entry: QueuedMessage) -> str:
    return text_hash(json.dumps([entry["to"], entry["key"], required_kept_id(entry), entry.get("director_id"),
                                entry.get("director_heading"), entry["text"]]))


def needs_no_director(entry: QueuedMessage) -> bool:
    """The run was stopped or replaced, so its director gets nothing."""
    return entry.get("run_stopped", False)


def prepare_result(entry: QueuedMessage) -> None:
    """Apply the same transition before a read, claim, resume or queue rewrite."""
    transport = result_transport(entry)
    if "result_context" not in entry:
        stopped = bool(entry.get("after_stop") or
                       transport and "stopped before this result was ready." in entry["text"].partition("\n")[0])
        entry["result_context"] = ResultContext(role="handoff" if transport else "source", after_stop=stopped)
    entry["after_stop"] = entry["result_context"]["after_stop"]
    _ = entry.setdefault("worker_delivery", "director-only" if transport or entry.get("after_stop") else "unread")
    if needs_no_director(entry):
        entry["director_delivery"] = "confirmed"
        entry["director_proof"] = result_proof(entry)
        if entry["after_stop"]:
            # The stopped worker cannot take the result. The row leaves the queue with the worker.
            _ = entry.pop("kept_after_busy", None)
    if entry.get("director_delivery") == "confirmed" and entry.get("director_proof") == result_proof(entry):
        entry["result_director_accepted"] = True
        entry["duty_due"] = False
        return
    if (transport or not active_kept(entry) or entry.get("after_stop") or entry.get("result_escalated")
            or "resume_failure" in entry or "result_director_accepted" in entry
            or entry.get("director_delivery") in ("pending", "confirmed")
            or now().timestamp() >= entry.get("kept_notice_at", 0)):
        entry["director_delivery"] = "pending"
        entry["result_director_accepted"] = False
    else:
        entry["director_delivery"] = "worker-only"


def result_rows_locked(path: Path) -> list[QueueRow]:
    rows = _read_queue_rows(path)
    changed = False
    for index, row in enumerate(rows):
        if not isinstance(row, ReadableQueueRow) or not result_message(row.message):
            continue
        entry = row.message
        prior = entry.copy()
        # Main can stop after the last worker copy and before the director handoff.
        if (entry["reason"] == RUN_RESULT and "director_delivery" not in entry
                and delivery_copies([kept_attempt_key(entry)], _saved_mailbox_key(entry)) >= delivery_copy_limit()):
            entry["director_delivery"] = "pending"
        prepare_result(entry)
        if prior != entry:
            rows[index] = _new_queue_row(entry)
            changed = True
    if changed:
        _rewrite_queue(path, rows)
    return rows


def director_pending(entry: QueuedMessage) -> bool:
    return result_message(entry) and entry.get("director_delivery") == "pending" and not entry.get("tries_stopped")


def needs_release(entry: QueuedMessage) -> bool:
    return active_kept(entry) or director_pending(entry) or bool(entry.get("duty_due"))


def save_director_delivery(entry: QueuedMessage, *, accepted: bool) -> bool:
    """The kept ID identifies the result across worker claims. Never replace its director."""
    path = queue_path(entry["to"])
    with locked():
        rows = result_rows_locked(path)
        for index, row in enumerate(rows):
            if not isinstance(row, ReadableQueueRow):
                continue
            saved = row.message
            if (saved["reason"] != RUN_RESULT or saved["key"] != entry["key"]
                    or saved.get("kept_id") != required_kept_id(entry) or saved["to"] != entry["to"]):
                continue
            if saved["text"] != entry["text"]:
                return False
            if accepted and (not entry.get("director_id") or saved.get("director_id") != entry.get("director_id")
                             or saved.get("director_heading") != entry.get("director_heading")):
                return False
            if "director_id" in saved:
                entry["director_id"] = saved["director_id"]
            elif "director_id" in entry:
                saved["director_id"] = entry["director_id"]
            entry["result_director_accepted"] = accepted or saved.get("result_director_accepted", False)
            if heading := entry.get("director_heading"):
                entry["director_heading"] = saved.setdefault("director_heading", heading)
            saved["result_director_accepted"] = entry["result_director_accepted"]
            saved["director_delivery"] = "confirmed" if entry["result_director_accepted"] else "pending"
            if entry["result_director_accepted"]:
                saved["duty_due"] = entry["duty_due"] = False
                saved["director_proof"] = result_proof(saved)
                entry["director_proof"] = saved["director_proof"]
            entry["director_delivery"] = saved["director_delivery"]
            rows[index] = _new_queue_row(saved)
            if rows[index].raw != row.raw:
                _rewrite_queue(path, rows)
            return True
    return False


def resume_run_results(identity: staff.StaffId) -> None:
    """Give a resumed worker one bounded retry period. Keep the director receipt."""
    reconcile_run_results(identity, resume=True)


def _result_dispatch(identity: staff.StaffId) -> tuple[str, str]:
    """Return the latest pass ID and the closed pass ID when known."""
    from scripts.direct import progress_history
    from scripts.herdr import worker_panes

    current = progress_history.recorded_dispatch_run(identity)
    if isinstance(current, progress_history.RecordedDispatchRun):
        member = staff.local_snapshot().by_id(identity)
        if member is not None:
            passed = worker_panes.worker_pass(member, current.directory)
            instance = passed.get("instance_id")
            if isinstance(instance, str) and instance:
                if passed.get("status") in ("completed", "error", "canceled", "interrupted"):
                    return instance, instance
                if passed.get("status") in ("active", "refused"):
                    return instance, ""
    return "", ""


def reconcile_run_results(identity: staff.StaffId, *, resume: bool = False, ended: str = "") -> None:
    """Remove only parked results whose pass ended or changed."""
    owner = staff_queue_key(identity)
    path = queue_path(owner)
    if not path.exists():
        return
    wake = changed = False
    unclaimed: set[str] = set()
    with locked():
        rows = result_rows_locked(path)
        instance, closed = ("", ended) if ended else _result_dispatch(identity)
        receipts: list[str] = []
        for index in reversed(range(len(rows))):
            row = rows[index]
            if not isinstance(row, ReadableQueueRow):
                continue
            entry = row.message
            if entry["reason"] != RUN_RESULT or _saved_mailbox_key(entry) != owner:
                continue
            linked = entry.get("result_pass")
            if (linked and entry.get("result_director_accepted") and not entry.get("duty_due") and not active_kept(entry)
                    and (linked == closed or instance and linked != instance)):
                if receipt := entry.get("kept_receipt"):
                    receipts.append(receipt)
                if "kept_id" in entry:
                    receipts.append(kept_attempt_key(entry))
                del rows[index]
                changed = True
                continue
            if not worker_result_unread(entry) or not resume or ("result_pass" in entry and (closed or not instance or linked != instance)):
                continue
            # A timer marker does not guarantee a delivery attempt before the deadline.
            wake = True
            if linked and "kept_id" in entry and not entry.get("kept_receipt"):
                unclaimed.add(entry["kept_id"])
            if not active_kept(entry):
                _ = entry.pop("tries_stopped", None)
                if director_pending(entry):
                    entry["result_director_accepted"] = False
                entry["result_escalated"] = True
                entry["kept_notice_at"] = now().timestamp() + conf.read("send").number("session_batch_minutes") * 60
                entry["kept_after_busy"] = True
                rows[index] = _new_queue_row(entry)
                changed = True
        if changed:
            _rewrite_queue(path, rows)
            _forget_kept_receipts_locked(receipts)
    if wake:
        owned = request_result_delivery(identity)
        _ = _resume_requests.set(frozenset(unclaimed) if owned else frozenset())


class CanceledRunResult(Result):
    """The owner explicitly canceled the matching pass."""


class FailedResume(NamedTuple):
    reason: str
    details: str = ""


def send_worker_result(member: staff.StaffRow, entry: QueuedMessage, receipt: str) -> Result:
    from scripts.agents import detached_runs

    start = time.monotonic()
    while True:
        result = _try_worker_result(member, entry, receipt)
        if isinstance(result, Result):
            return result
        if not detached_runs.retry_pane_change(result.reason, start):
            break
    reason = " ".join(result.reason.splitlines())
    run_id = (entry["key"] or "").removeprefix("detached-run:")
    if not entry.get("result_director_accepted") or entry.get("resume_failure", "").partition("\n")[0] != reason:
        print(f"deliver-kept: {run_id}: {reason}", file=sys.stderr)
    if not entry.get("resume_failure"):
        if report_resume_failure(member.id, run_id, reason, result.details):
            entry["result_director_accepted"] = True
    return Result("retry", reason)


def _try_worker_result(member: staff.StaffRow, entry: QueuedMessage, receipt: str) -> Result | FailedResume:
    from scripts.agents import detached_runs
    from scripts.direct import progress_history
    from scripts.herdr import worker_panes

    key = entry["key"] or ""
    run_id = key.removeprefix("detached-run:")
    if not run_id or run_id == key or Path(run_id).name != run_id:
        return FailedResume("invalid detached run ID")
    if not isinstance(member.parent, staff.ReportsTo):
        return FailedResume("the worker has no parent")
    with worker_panes.worker_lock(member.parent.id, staff.WorkerName.parse(member.name)) as hold:
        if isinstance(hold, worker_panes.Kept):
            return Result("retry", "The worker lock is busy.")
        if not hold.owns(member):
            return FailedResume("the worker lock belongs to another worker")
        current = progress_history.recorded_dispatch_run(member.id)
        if current is progress_history.DispatchRunNotRecorded.MISSING and "result_pass" not in entry:
            return send_kept(entry, receipt)
        if not isinstance(current, progress_history.RecordedDispatchRun):
            return FailedResume("the worker has no recorded dispatch")
        run = current.directory
        passed = worker_panes.worker_pass(member, run)
        instance = passed.get("instance_id")
        if not instance or ("result_pass" in entry and instance != entry["result_pass"]):
            return FailedResume("the worker pass does not match the detached result")
        record = detached_runs.matching_finished_result(member, run, passed, run_id)
        if record is None:
            return FailedResume("no finished run matches the worker pass")
        if passed.get("status") == "canceled":
            return CanceledRunResult("skipped", "The director canceled the worker pass.")
        if progress_history.parked_worker_pass(passed):
            stage = detached_runs.result_submission_pass(passed)
            if not isinstance(stage, detached_runs.ResultSubmissionPass):
                return FailedResume("the parked pass changed", detached_runs.resume_details(record))
            try:
                failure = detached_runs.resume_result_worker(member, hold, run, stage)
            except (Exception, SystemExit) as error:
                failure = f"cannot restore the parked worker: {error}"
            if failure:
                return FailedResume(failure, detached_runs.resume_details(record))
        log = run / detached_runs.DETACHED_RUNS_DIR / (run_id + ".log")
        entry["text"] = entry["text"].replace(f"\nLog: {record['log']}\n", f"\nLog: {log}\n", 1)
        if entry["text"].endswith(f"\nLog: {record['log']}"):
            entry["text"] = entry["text"].removesuffix(record["log"]) + str(log)
        return send_kept(entry, receipt)


def keep_failed_worker_notice(identity: staff.StaffId, sender: str, body: str, stamp: SenderStamp, key: str) -> Result:
    """Save the notice before the turn hook settles it."""
    owner = staff_queue_key(identity)
    message = Message(owner, sender, body.split("\n", 1)[0], body, key, stamp=stamp)
    enqueue(message, RELAY_FAILED, now(), recipient=StableRecipient(owner), order=new_queue_order(),
            kept_after_busy=True)
    review_hold.mark_kept(identity)
    _ = review_hold.start_kept_delivery(identity)
    return Result("kept", f"saved the worker notice in the mailbox for {owner}")


def keep_after_busy_lock(message: Message, options: Options, director: staff.StaffRow, membership: staff.StaffSnapshot,
                         started: datetime, error: str, *, keeps: bool) -> Result:
    """Keep the message in the recipient's queue when another delivery holds the lock past the delivery timeout.

    deliver-kept sends it when the lock is free. A group release or a pause message has its own store, so it fails.
    """
    if not keeps:
        return Result("failed", f"not sent: {director.name}: {error}")
    reason = f"{director.name}: {error}, so it is kept for it"
    message.acceptance.start()
    if isinstance(options.result_context, dict):
        message = replace(message, result_context=options.result_context)
    if options.review_delivery and isinstance(options.recipient_identity, LogicalRecipientIdentity):
        # The next send finds a missed copy by this person.
        message = replace(message, review_queue_recipient=options.recipient_identity.name)
    enqueue(message, reason, started, recipient=StableRecipient(staff_queue_key(director.id)),
            order=new_queue_order() if options.to != USER else LEGACY_QUEUE_ORDER, membership=membership,
            kept_after_busy=True, after_stop=stopped_result(options.result_context))
    _save_transport_proof(message.acceptance, "rejected")
    _ = review_hold.request_kept_delivery(director.id)
    return Result("queued", reason)


def kept_key_status(entry: QueuedMessage, state: KeyState, addresses: Iterable[str]) -> ClaimGranted | RepeatAccepted | RepeatPending:
    """Check the original key for delivery to this recipient."""
    if queued_once(entry):
        # The original key records queue acceptance. Only the retry receipt proves delivery.
        return ClaimGranted()
    if "acknowledged" in state:
        return RepeatAccepted(ONCE_ACCEPTED)
    pending = pending_deliveries(state)
    status: ClaimGranted | RepeatPending = ClaimGranted()
    # A review key identifies one attempt across retries. A batch can record delivery
    # under the staff ID before another copy enters the staff mailbox.
    owner = _saved_mailbox_key(entry)
    key = entry["key"]
    review_owner = (owner.removeprefix(STAFF_PREFIX)
                    if key and key.startswith("review:") and owner.startswith(STAFF_PREFIX) else None)
    if review_owner:
        addresses = (*addresses, review_owner)
    for address in addresses:
        attempt = pending.get(address)
        reservation = attempt.get("postmaster") if attempt is not None else None
        if reservation is not None:
            if reservation["stage"] == "resolved" and reservation["outcome"] == "delivered":
                return RepeatAccepted(ONCE_ACCEPTED)
            if reservation["stage"] != "resolved":
                if entry["reason"] == REPEAT_KEPT:
                    # This row uses its own receipt. The earlier attempt cannot block it.
                    continue
                status = RepeatPending(POSTMASTER_UNCONFIRMED)
                continue
        last = state["last"].get(address)
        if (last is not None and (address == review_owner or last >= entry["time"])
                and accepted_wait(state, address, last) is None
                and (attempt is None or attempt["started"] != last)):
            return RepeatAccepted(ONCE_ACCEPTED)
    return status


def staff_key_before_wait(message: Message, options: Options, director: staff.StaffRow | NoStaffRecipient,
                          recipient: ClaudeRecipientIdentity | NoRelayReplyMailbox, attempt: StableRecipient,
                          stable: StableRecipient, window: timedelta | None, at: datetime, *,
                          eligible: bool, after_wait: bool = False) -> Result | None:
    """Check the delivery claim for the selected recipient."""
    key = message.key
    if not eligible or key is None or not isinstance(director, staff.StaffRow):
        return None
    kept = options.kept_entry
    worker_notice = key.startswith("worker-completion:")
    addresses = (attempt.value,)
    if kept is not None or worker_notice and stable.value == staff_queue_key(director.id):
        native = (conversation_recipient(recipient).address if isinstance(recipient, StaffClaudeRecipient)
                  else SESSION_PREFIX + str(director.current_session))
        addresses = tuple(dict.fromkeys((attempt.value, staff_queue_key(director.id), native)))
        _ = recover_relay_body(message, stable, addresses, options.timeout, retry_kept=kept is not None,
                               batch_key=kept["key"] if kept else None)
    with key_states() as states:
        state = states.get(key, {"last": {}})
        if kept is not None and isinstance(kept_key_status(kept, state, addresses), RepeatAccepted):
            return Result("skipped", ONCE_ACCEPTED)
        for address in addresses:
            if address != attempt.value and not worker_notice:
                marker = pending_deliveries(state).get(address)
                if marker is None or "recipient" in marker:
                    continue
            prior = postmaster_claim(states, key, address, review_delivery=message.review_delivery)
            if isinstance(prior, RepeatAccepted):
                if kept is None:
                    return prior.skipped(review_delivery=message.review_delivery)
                if prior.wait is not HandoffWait.QUEUED:
                    return Result("skipped", ONCE_ACCEPTED)
            elif isinstance(prior, RelayTriesExhausted):
                if kept is None:
                    return ExhaustedRelayDelivery("failed", prior.reason)
                # The queue already owns the message. Retry it under the same key.
                release_postmaster_claim(state, address, pending_deliveries(state)[address])
            elif isinstance(prior, RepeatUnconfirmed):
                if kept is None or isinstance(prior, BatchSubmissionUnconfirmed):
                    return UnconfirmedRepeatDelivery("failed", prior.reason)
                release_postmaster_claim(state, address, pending_deliveries(state)[address])
            elif isinstance(prior, RepeatPending):
                return Result("pending", prior.reason)
    if kept is None and isinstance(recipient, StaffClaudeRecipient):
        prior = _legacy_staff_reservation(key, recipient)
        if isinstance(prior, RelayTriesExhausted):
            return ExhaustedRelayDelivery("failed", prior.reason)
        if isinstance(prior, RepeatAccepted):
            return prior.skipped(review_delivery=message.review_delivery)
        if isinstance(prior, RepeatPending):
            return Result("pending", prior.reason)
    if kept is None and (worker_notice or after_wait):
        prior = recorded_delivery(replace(message, to=stable.value), window, at, aliases=addresses)
        if isinstance(prior, RepeatAccepted):
            return prior.skipped(review_delivery=message.review_delivery)
    return None


@dataclass(frozen=True)
class PeerMailbox:
    address: str

    @property
    def conversation(self) -> str:
        return self.address


@dataclass(frozen=True)
class RemovedStaffMailbox:
    address: str
    completeness: staff.StaffCompleteness
    conversation: str = ""


KeptMember = staff.StaffRow | ConversationRecipient | CodexQueueOwner | PeerMailbox | RemovedStaffMailbox


def kept_identity(mailbox: ClaudeMailbox) -> staff.StaffId:
    return mailbox.staff_id if isinstance(mailbox, StaffClaudeRecipient) else staff.StaffId(mailbox.address)


def kept_member(identity: staff.StaffId) -> KeptMember:
    if identity.startswith("peer:"):
        return PeerMailbox(identity)
    if identity.startswith(CODEX_PREFIX):
        return CodexQueueOwner(identity.removeprefix(CODEX_PREFIX))
    if identity.startswith(SESSION_PREFIX):
        return ConversationRecipient(machine(), identity.removeprefix(SESSION_PREFIX))
    membership = staff.authority_snapshot()
    return membership.by_id(identity) or RemovedStaffMailbox(staff_queue_key(identity), membership.completeness)


def kept_owner(member: KeptMember) -> str:
    return staff_queue_key(member.id) if isinstance(member, staff.StaffRow) else member.address


def kept_session(member: KeptMember) -> str:
    return str(member.current_session) if isinstance(member, staff.StaffRow) else member.conversation


class KeptBatchRetry(NamedTuple):
    exit_code: int


def report_result_staff_error(entry: QueuedMessage, error: staff.StaffUnreadable) -> None:
    """Use the saved director ID when the staff record cannot supply a route."""
    if entry["reason"] != RUN_RESULT or "kept_id" not in entry or entry.get("result_director_accepted"):
        return
    with result_handoff_turn(entry) as acquired:
        if acquired:
            queue_result_staff_error(entry, error)


def queue_result_staff_error(entry: QueuedMessage, error: staff.StaffUnreadable) -> None:
    assert "kept_id" in entry
    resolve_result_owner(entry)
    reason = f"The staff record is unreadable. {error}. The worker result stays in the queue."
    details = entry.get("result_details")
    entry["director_heading"] = reason + ("\n" + details if details else "")
    if not save_director_delivery(entry, accepted=False) or result_director_accepted(entry):
        return
    director = entry.get("director_id")
    if not director or staff_queue_key(director) == entry["to"]:
        return
    notice_key = "result-staff-error:" + entry["kept_id"]
    if queued_result_transport(entry):
        if once_accepted(notice_key):
            return
    else:
        address = staff_queue_key(director)
        notice = Message(address, "send.py", "Run result", director_text(entry),
                         RESULT_HANDOFF + entry["kept_id"], once_per_key=True, result_context=handoff_context(entry))
        membership = staff.StaffSnapshot((), completeness=staff.StaffCompleteness.INCOMPLETE)
        enqueue(notice, reason, now(), recipient=StableRecipient(address), membership=membership,
                kept_after_busy=True, after_stop=entry.get("after_stop", False))
    if review_hold.request_kept_delivery(director):
        record_once(notice_key)


@dataclass
class KeptTry:
    """One try to deliver the messages of a mailbox."""
    failed: bool = False
    reason: str = "The try ended before a send."
    entries: list[QueuedMessage] = field(default_factory=list)

    def busy(self, reason: str) -> None:
        self.failed, self.reason = True, reason


@contextmanager
def log_kept_try(identity: staff.StaffId) -> Generator[KeptTry]:
    """Give the log the reason and the duration of each try without a delivery."""
    started = time.monotonic()
    tried = KeptTry()
    try:
        yield tried
    except BaseException as error:
        tried.busy(f"{type(error).__name__}: {error}")
        raise
    finally:
        if tried.failed:
            review_hold.log_failed_try(identity, " ".join(tried.reason.split()), time.monotonic() - started,
                                       [item["kept_id"] for item in tried.entries if "kept_id" in item])


def deliver_kept(identity: staff.StaffId) -> int | KeptBatchRetry:
    """Only one drain can claim this mailbox. Ordinary sends never need its lock."""
    with log_kept_try(identity) as tried:
        return _deliver_kept(identity, tried)


def _deliver_kept(identity: staff.StaffId, tried: KeptTry) -> int | KeptBatchRetry:
    review_hold.prepare_message_keys(STATE, now())
    try:
        member = kept_member(identity)
    except staff.StaffUnreadable as error:
        with locked():
            rows = result_rows_locked(queue_path(staff_queue_key(identity)))
        for row in rows:
            if isinstance(row, ReadableQueueRow):
                report_result_staff_error(row.message, error)
        raise
    with ExitStack() as turns:
        if not turns.enter_context(kept_turn(kept_owner(member))):
            tried.busy("Another delivery holds the mailbox.")
            return 0
        if isinstance(member, staff.StaffRow):
            row = member
        else:
            membership = staff.authority_snapshot()
            row = (membership.session_member(member.conversation) if isinstance(member, ConversationRecipient)
                   else membership.by_current_session(member.conversation))
        lock_id = row.id if row is not None else identity
        # Keep the native queue exclusive with pending and the member exclusive with other drains.
        # Mark the wait first. A return below must not lose the wake at the next unlock.
        if lock_id != identity:
            review_hold.mark_native_waiter(lock_id, identity)
        if isinstance(member, ConversationRecipient) and row is not None:
            if not turns.enter_context(kept_turn(staff_queue_key(row.id))):
                tried.busy("Another delivery holds the staff mailbox.")
                review_hold.mark_kept(identity)
                return EXIT["failed"]
        with review_hold.try_pause_lock(lock_id) as available:
            if available:
                review_hold.clear_kept_mark(identity)
                if isinstance(current_director_hold(lock_id), review_hold.DirectorPauseHold):
                    tried.busy("The recipient is paused.")
                    return EXIT["failed"] if lock_id != identity else 0
        if not available:
            tried.busy("The conversation lock is busy.")
            review_hold.mark_kept(identity)
            _ = check_kept_notices(member)
            return EXIT["failed"] if lock_id != identity else 0
        with ExitStack() as delivery:
            paths, entries, receipt = claim_kept(member, delivery=delivery)
            retrying_resume = bool(entries and entries[0].get("resume_failure") and entries[0].get("result_director_accepted"))
            tried.entries = entries
            code = deliver_kept_group(member, paths, entries, receipt, tried)
            tried.failed = bool(code)
            schedule = _mailbox_retries.get()
            if schedule and schedule.owner == kept_owner(member):
                schedule.due.difference_update(required_kept_id(item) for item in entries)
            elif code and retrying_resume and review_hold.kept_marker(identity).exists():
                # Give the next group a turn if an earlier resume still fails.
                _ = report_late_kept(member, entries)
                paths, entries, receipt = claim_kept(member, delivery=delivery)
                _ = deliver_kept_group(member, paths, entries, receipt)
    # A keeper can arrive after the claim and lose its own try for the drain lock.
    if not code and not (schedule and schedule.due) and review_hold.kept_marker(identity).exists():
        _ = review_hold.start_kept_delivery(identity)
    if code:
        review_hold.mark_kept(identity)
        _ = report_late_kept(member, entries)
        if any(item.get("review_batch") and (item["key"] or "").startswith("producer-batch:") for item in entries):
            return KeptBatchRetry(code)
    return code


def kept_attempt_key(entry: QueuedMessage) -> str:
    # A new group receipt must not reset the count for a row that was already in the queue.
    key = entry["key"]
    if key and key.startswith("producer-batch:") and entry.get("review_batch") and queued_once(entry):
        return key
    assert "kept_id" in entry
    return "kept-attempt:" + (entry.get("review_notice") or entry["kept_id"])


def active_kept(entry: QueuedMessage) -> bool:
    return bool(entry.get("kept_after_busy") and not entry.get("delivered_unconfirmed"))


def window_notice(entry: QueuedMessage) -> bool:
    key = entry["key"] or ""
    return key.startswith("missing-recipient:") and ":window:" in key


def select_kept_store(owner: str, mixed: bool, delivery: ExitStack) -> tuple[bool, KeyStates]:
    """Alternate stores across worker runs. Never substitute one store for the other."""
    directory = STATE / "notice-recovery"
    turn = directory / (text_hash(owner) + ".ordinary")
    recovery = not (mixed and turn.exists())

    def read(use_recovery: bool) -> KeyStates:
        if use_recovery:
            directory.mkdir(mode=0o700, exist_ok=True)
            return cast(KeyStates, review_hold.read_message_keys(directory, require_readable=True, state=STATE))
        return read_key_states(require_readable=True)

    try:
        states = read(recovery)
    except (OSError, ValueError):
        if not mixed:
            raise
        recovery = not recovery
        states = read(recovery)
    if recovery:
        _ = delivery.callback(_notice_keys.reset, _notice_keys.set(directory))
        if mixed:
            turn.touch()
    else:
        turn.unlink(missing_ok=True)
    return recovery, states


@dataclass
class MailboxRetrySchedule:
    owner: str
    at: float
    ready: bool
    ordinary_at: float = 0.0
    delay: float = 0.0
    result_at: float = math.inf
    notice_at: float = math.inf
    earliest_deferred: float = math.inf
    due: set[str] = field(default_factory=set)
    retained: bool = False
    started: bool = False
    ordinary: bool = False
    notice_attempted: bool = False

    def result_delay(self, entry: QueuedMessage) -> float:
        return 60 if result_transport(entry) else min(30, review_hold.batch_retry_seconds())

    def notice_deadline(self, entry: QueuedMessage) -> float:
        if active_kept(entry) and entry["reason"] in (WORKER_UNCONFIRMED, RUN_RESULT, LOCAL_BROADCAST, REMOTE_BROADCAST):
            return entry.get("kept_notice_at", math.inf)
        return math.inf

    def observe(self, entry: QueuedMessage) -> bool:
        if not needs_release(entry) or _saved_mailbox_key(entry) != self.owner:
            return False
        if result_message(entry):
            self.result_at = min(self.result_at, self.at + self.result_delay(entry))
        else:
            self.ordinary = True
        notice = self.notice_deadline(entry)
        if notice > self.at:
            self.notice_at = min(self.notice_at, notice)
        return True

    def defer(self, entry: QueuedMessage, saved: dict[str, str]) -> bool:
        row_id = entry.get("kept_id", "")
        if row_id in self.due:
            # An earlier claim of this wake found the row due.
            return False
        if result_message(entry):
            if self.ready and active_kept(entry) and not result_transport(entry):
                return False
            deadline = float(saved.get("retry:" + required_kept_id(entry), "0"))
            delay = self.result_delay(entry)
            if not math.isfinite(deadline) or deadline > self.at + delay:
                return False
            # Each result has its own retry time in a mixed mailbox.
            last_try = deadline - delay
        else:
            last_try = self.ordinary_at - self.delay
            deadline = 0.0 if self.ready else self.ordinary_at
            missed = saved.get("retry:" + row_id)
            if missed:
                with suppress(ValueError):
                    earlier = float(missed)
                    if math.isfinite(earlier):
                        deadline = min(deadline, earlier)
        if deadline <= self.at or last_try < self.notice_deadline(entry) <= self.at:
            return False
        self.earliest_deferred = min(self.earliest_deferred, deadline)
        return True

    def recover(self, *, check_turns: bool = False) -> float:
        # Only a complete read can defer a wake. After a failed claim, collect all available times.
        saved = kept_claim(self.owner) if check_turns else {}
        for path in sorted(queue_path(self.owner).parent.glob("*.jsonl")):
            for row in _read_queue_rows(path, claims_needed=False):
                if not isinstance(row, ReadableQueueRow):
                    if check_turns:
                        return self.at
                    continue
                if self.observe(row.message) and check_turns and not self.defer(row.message, saved):
                    return self.at
        return min(self.earliest_deferred, self.notice_at)


_mailbox_retries: ContextVar[MailboxRetrySchedule | None] = ContextVar("mailbox_retries", default=None)


def claim_kept(member: KeptMember, *, delivery: ExitStack | None = None) -> tuple[list[Path], list[QueuedMessage], str]:
    owner = kept_owner(member)
    folder = queue_path(owner).parent
    paths: list[Path] = []
    entries: list[QueuedMessage] = []
    addresses = (owner, SESSION_PREFIX + kept_session(member))
    with locked():
        queues = {path: result_rows_locked(path) for path in sorted(folder.glob("*.jsonl"))}
        # Keep the same receipt store across retries, even after the main file becomes readable.
        recovery = {row.message["kept_id"] for row in queues.get(queue_path(owner), ())
                    if isinstance(row, ReadableQueueRow) and active_kept(row.message)
                    and "kept_id" in row.message and _saved_mailbox_key(row.message) == owner
                    and window_notice(row.message) and ":window:recovery:" in (row.message["key"] or "")}
        use_recovery = False
        if recovery and delivery is not None:
            mixed = any(isinstance(row, ReadableQueueRow) and active_kept(row.message)
                        and _saved_mailbox_key(row.message) == owner and row.message.get("kept_id") not in recovery
                        for rows in queues.values() for row in rows)
            use_recovery, states = select_kept_store(owner, mixed, delivery)
        else:
            states = read_key_states(require_readable=True)
        sent: list[QueuedMessage] = []
        saved = kept_claim(owner)
        schedule = _mailbox_retries.get()
        if schedule and schedule.owner != owner:
            schedule = None
        other_claims: dict[str, str] = {}
        pending_receipts: set[str] = set()
        for path, rows in queues.items():
            for index, row in enumerate(rows):
                if not isinstance(row, ReadableQueueRow):
                    continue
                entry = row.message
                if schedule:
                    if not schedule.observe(entry):
                        continue
                elif not needs_release(entry) or _saved_mailbox_key(entry) != owner:
                    continue
                identity = required_kept_id(entry)
                ticket_key = "turn:" + identity
                if ticket_key in saved:
                    other_claims[ticket_key] = saved[ticket_key]
                retry_key = "retry:" + identity
                if schedule and schedule.defer(entry, saved):
                    for key in (retry_key, identity):
                        if key in saved:
                            other_claims[key] = saved[key]
                    continue
                if (identity in recovery) != use_recovery:
                    if identity in saved:
                        other_claims[identity] = saved[identity]
                    review_hold.mark_kept(staff.StaffId(owner.removeprefix(STAFF_PREFIX)))
                    continue
                old = entry.get("kept_receipt", "")
                status = kept_receipt_status(states.get(old)) if old else KeptReceipt.UNUSED
                key = entry["key"]
                accepted = status is KeptReceipt.ACCEPTED or bool(key) and isinstance(
                    kept_key_status(entry, states.get(key, {"last": {}}), addresses), RepeatAccepted)
                if arrival_unsaved(entry, states):
                    # The sender still needs the arrival warning. This receipt prevents a second copy.
                    pending_receipts.add(old)
                    if path not in paths:
                        paths.append(path)
                    entries.append(entry)
                    continue
                if status is KeptReceipt.ACCEPTED:
                    closes = unit_result(entry, member)
                    if closes:
                        close_unit_result_locked(entry)
                    if closes or not director_pending(entry) and not entry.get("duty_due"):
                        sent.append(entry)
                        continue
                    if worker_result_unread(entry):
                        entry["worker_delivery"] = "consumed"
                        _ = entry.pop("kept_after_busy", None)
                        rows[index] = _new_queue_row(entry)
                        _rewrite_queue(path, rows)
                if status is KeptReceipt.FAILED:
                    # The claim file assigns the replacement. Preserve the failed key record.
                    del entry["kept_receipt"]
                elif status is KeptReceipt.PENDING:
                    pending_receipts.add(old)
                if key:
                    if accepted and not director_pending(entry) and not entry.get("duty_due"):
                        sent.append(entry)
                        continue
                if path not in paths:
                    paths.append(path)
                entries.append(entry)
        # A parked row keeps its last turn when the director takes the retry.
        def turn_order(item: QueuedMessage) -> int:
            return max(item["turn_order"], claimed_turn(saved.get("turn:" + required_kept_id(item))))

        entries.sort(key=turn_order)
        if schedule:
            if not schedule.started:
                # A result can leave the mailbox before the missed ordinary turns.
                if schedule.result_at < math.inf or any(
                        "retry:" + required_kept_id(item) in saved for item in entries):
                    schedule.due.update(required_kept_id(item) for item in entries)
                schedule.started = True
            else:
                # Each due row has one turn in a mixed mailbox.
                schedule.retained = False
                for item in entries:
                    identity = required_kept_id(item)
                    if identity not in schedule.due:
                        schedule.retained = True
                        for key in (identity, "retry:" + identity):
                            if key in saved:
                                other_claims[key] = saved[key]
                entries = [item for item in entries if required_kept_id(item) in schedule.due]
        candidates = entries
        if len(entries) > 1:
            def group(entry: QueuedMessage) -> tuple[int, str]:
                key = kept_attempt_key(entry)
                if ("review_notice" in entry or result_message(entry) or "unread_header" in entry or "initial_receipt" in entry or entry["reason"] == WORKER_UNCONFIRMED or entry.get("socket_reply")
                        or isinstance(member, RemovedStaffMailbox) or is_delivery_notice(entry["key"] or "")
                        or states.get(key, {"last": {}}).get("absence_checks")
                        or states.get(key, {"last": {}}).get("socket_failures")):
                    return 0, key
                count = states.get(key, {"last": {}}).get("delivery_copies", {}).get(owner, 0)
                return count, key if key.startswith("producer-batch:") or (entry["key"] or "").startswith("kept-handoff:") else ""

            first = group(entries[0])
            selected = [entry for entry in entries if group(entry) == first]
            if len(selected) != len(entries):
                for item in entries:
                    if group(item) != first and (identity := required_kept_id(item)) in saved:
                        other_claims[identity] = saved[identity]
                review_hold.mark_kept(staff.StaffId(owner.removeprefix(STAFF_PREFIX)))
                entries = selected
        receipts = {entry.get("kept_receipt", "") for entry in entries}
        receipt = receipts.pop() if len(receipts) == 1 else ""
        receipt = receipt or f"kept:{uuid.uuid4().hex}"
        # Keep an uncertain attempt intact until its receipt resolves.
        for entry in entries:
            old = entry.get("kept_receipt", "")
            if old in pending_receipts:
                receipt = AcceptedReceipt(old) if arrival_unsaved(entry, states) else old
                subset = [item for item in entries if item.get("kept_receipt") == old]
                if len(subset) != len(entries):
                    review_hold.mark_kept(staff.StaffId(owner.removeprefix(STAFF_PREFIX)))
                entries = subset
                break
        settle_queue_waits_locked(sent, member if isinstance(member, staff.StaffRow) else None)
        dropped = {id(entry) for entry in sent}
        if dropped:
            for path, rows in queues.items():
                updated = [row for row in rows if not isinstance(row, ReadableQueueRow) or id(row.message) not in dropped]
                if len(updated) != len(rows):
                    _rewrite_queue(path, updated)
            sync_folder(folder)
            for item in sent:
                log_kept_locked(item, "delivered", "recovered receipt")
        claim = {item["kept_id"]: receipt for item in entries if "kept_id" in item}
        if schedule and schedule.due:
            # Save missed turns with the selected group. A selected row drops its old retry key.
            for item in candidates:
                identity = required_kept_id(item)
                if identity not in claim and not result_message(item):
                    other_claims["retry:" + identity] = str(schedule.at + 1)
        claim.update(other_claims)
        for item in sent:
            _ = claim.pop("turn:" + required_kept_id(item), None)
        if entries:
            ticket = str(next_queue_order_locked().value)
            for item in entries:
                identity = required_kept_id(item)
                claim["turn:" + identity] = ticket
                if schedule and result_message(item):
                    claim["retry:" + identity] = str(schedule.at + schedule.result_delay(item))
                elif schedule and schedule.ordinary_at - schedule.delay < schedule.notice_deadline(item) <= schedule.at:
                    schedule.notice_attempted = True
        if claim and claim != saved:
            path = kept_claim_path(owner)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_atomic(path, json.dumps(claim))
        for entry in entries:
            entry["kept_receipt"] = receipt
        finished = [entry["kept_receipt"] for entry in sent if "kept_receipt" in entry]
        finished.extend(key for item in sent if (key := kept_attempt_key(item)).startswith("kept-attempt:"))
        _forget_kept_receipts_locked(finished)
    return paths, entries, receipt


def director_text(entry: QueuedMessage, heading: str = "") -> str:
    heading = heading or entry.get("director_heading", "")
    return f"{heading}\nFrom {entry['from']}:\n{entry['text']}".rstrip("\n")


def queued_result_transport(entry: QueuedMessage) -> bool:
    director = entry.get("director_id")
    if not director or "kept_id" not in entry or entry["reason"] != RUN_RESULT:
        return False
    target = staff_queue_key(director)
    return queued_director_copy(target, RESULT_HANDOFF + entry["kept_id"])


def queued_director_copy(target: str, key: str) -> bool:
    if any(matches_director_copy(item, target, key) for item in read_queue(queue_path(target))):
        return True
    # Older senders saved the staff address on a native Codex row or a peer row.
    folder = STATE / "queue"
    return any(matches_director_copy(item, target, key) for pattern in ("codex_*.jsonl", "peer_*.jsonl")
               for path in folder.glob(pattern) for item in read_queue(path))


def director_address(item: QueuedMessage) -> str:
    if item["to"].startswith(CODEX_PREFIX):
        return item.get("review_recipient", item["to"])
    return item["to"]


def matches_director_copy(item: QueuedMessage, target: str, key: str) -> bool:
    return ((item["key"] == key or (item["key"] or "").startswith(key + ":"))
            and director_address(item) == target)


class DirectorHandoff(Enum):
    QUEUED = "The director queue holds the result."
    NO_DIRECTOR = "no director"
    RETRY = "the director did not accept the message"
    ACCEPTED = "the director accepted the message"
    UNKNOWN = "the arrival of the copy stayed unknown"


def mailbox_row(member: KeptMember, entry: QueuedMessage, membership: staff.StaffSnapshot) -> staff.StaffRow | None:
    row = (member if isinstance(member, staff.StaffRow)
           else membership.session_member(member.conversation) if isinstance(member, ConversationRecipient)
           else membership.by_current_session(member.conversation))
    if isinstance(member, PeerMailbox):
        target = entry["to"]
        if target.startswith(STAFF_PREFIX):
            row = membership.by_id(staff.StaffId(target.removeprefix(STAFF_PREFIX)))
        else:
            row = (membership.session_member(target.removeprefix(SESSION_PREFIX)) if target.startswith(SESSION_PREFIX)
                   else membership.by_current_session(target.removeprefix(CODEX_PREFIX)))
    return row


def delivery_heading(name: str, copies: int) -> str:
    if not copies:
        return f"Not delivered yet: {name} does not have this message."
    return (f"Possibly delivered: {name} may already have this message ({copies} sends, receipt not confirmed). "
            + f"Check with {name} before you act; do not do the work twice.")


def review_alert(member: KeptMember, entry: QueuedMessage, copies: int) -> DirectorHandoff:
    """The deadline and the copy limit share one alert."""
    receipt = entry.get("review_notice")
    assert receipt
    key = "kept-handoff:" + receipt
    if once_accepted(key):
        return DirectorHandoff.ACCEPTED
    if hand_off_kept(member, entry, receipt, copies) is DirectorHandoff.ACCEPTED:
        return DirectorHandoff.ACCEPTED
    membership = staff.authority_snapshot()
    row = mailbox_row(member, entry, membership)
    heading = delivery_heading(row.name if row else entry["to"], copies)
    result = keep_for_reader(entry["to"], entry["from"], entry["text"], heading, receipt, membership,
                             context=OrdinaryMessage.ORDINARY)
    if result.outcome != "kept":
        return DirectorHandoff.RETRY
    record_once(key)
    return DirectorHandoff.ACCEPTED


def alert_worker_holder(worker: staff.StaffRow, key: str | None) -> None:
    """The queue keeps the words for the worker. The deadline sends the alert if this send fails."""
    with suppress(OSError, ValueError, RecipientResolutionFailed, staff.StaffRefused):
        for row in queue_rows_without_claims(queue_path(staff_queue_key(worker.id))):
            if isinstance(row, ReadableQueueRow) and row.message["key"] == key and "review_notice" in row.message:
                _ = review_alert(worker, row.message, 0)
                return


def result_handoff_turn(entry: QueuedMessage) -> AbstractContextManager[bool]:
    """Serialize resume failures, staff errors and releases for the same source row."""
    return delivery_turn(Message(entry["to"], "", "", "", kept_attempt_key(entry), sent_header=""))


def missing_result_details(entry: QueuedMessage, *shown: str) -> list[str]:
    """Return each detail line that the shown text does not have."""
    return [line for line in entry.get("result_details", "").splitlines() if not any(line in text for text in shown)]


def notice_body(entry: QueuedMessage) -> str:
    """Give the reader of a notice the exit status and the log path that a custom done text can omit."""
    return "\n".join([*missing_result_details(entry, entry["text"]), entry["text"]])


def hand_off_result(member: KeptMember, entry: QueuedMessage, sends: int) -> DirectorHandoff:
    if "director_id" not in entry and isinstance(member, staff.StaffRow) and isinstance(member.parent, staff.ReportsTo):
        entry["director_id"] = member.parent.id
    resolve_result_owner(entry)
    if not save_director_delivery(entry, accepted=False):
        return DirectorHandoff.RETRY
    if result_director_accepted(entry):
        return DirectorHandoff.ACCEPTED
    director = entry.get("director_id")
    if not director or staff_queue_key(director) == entry["to"] or staff.authority_snapshot().by_id(director) is None:
        return DirectorHandoff.RETRY
    if queued_result_transport(entry):
        return DirectorHandoff.QUEUED if review_hold.request_kept_delivery(director) else DirectorHandoff.RETRY
    name = member.name if isinstance(member, staff.StaffRow) else entry["to"]
    if failure := entry.get("resume_failure"):
        heading = f"The worker {name} could not resume. {failure}"
    elif entry.get("after_stop"):
        heading = f"The pass for {name} stopped before this result was ready."
    elif sends:
        heading = f"The worker {name} may already have this result. Check before you repeat the work."
    else:
        heading = f"The run result for {name} still awaits worker delivery."
    entry["director_heading"] = "\n".join([heading, *missing_result_details(entry, heading, entry["text"])])
    if not save_director_delivery(entry, accepted=False):
        return DirectorHandoff.RETRY
    if result_director_accepted(entry):
        return DirectorHandoff.ACCEPTED
    outcome = send_director_handoff(staff_queue_key(director), entry["director_heading"], entry, kept_attempt_key(entry))
    if outcome is DirectorHandoff.UNKNOWN and not end_unknown_handoff(member, entry):
        return DirectorHandoff.RETRY
    if outcome in (DirectorHandoff.ACCEPTED, DirectorHandoff.UNKNOWN) and not save_director_delivery(entry, accepted=True):
        return DirectorHandoff.RETRY
    return outcome


def end_unknown_handoff(member: KeptMember, entry: QueuedMessage) -> bool:
    """Return true if the duty has the result. The tries for the director can then end without a second copy."""
    if entry.get("after_stop"):
        # The duty gets only the short notice of a stopped pass.
        if report_late_kept(member, [entry]) is not None:
            return False
    else:
        result_fallback(entry, DIRECTOR_COPY_UNKNOWN)
        if entry.get("duty_due") is not False:
            return False
    with locked():
        log_kept_locked(entry, "kept", DIRECTOR_COPY_UNKNOWN + " The message-owner duty has the notice.", parked=True)
    return True


def hand_off_kept(member: KeptMember, entry: QueuedMessage, receipt: str, sends: int) -> DirectorHandoff:
    if entry["reason"] == RUN_RESULT:
        with result_handoff_turn(entry) as acquired:
            return hand_off_result(member, entry, sends) if acquired else DirectorHandoff.RETRY
    membership = staff.authority_snapshot()
    row = mailbox_row(member, entry, membership)
    if isinstance(member, RemovedStaffMailbox) or row is None:
        return DirectorHandoff.NO_DIRECTOR
    if not sends and "review_notice" not in entry and base_kind(row.kind) != "worker":
        return DirectorHandoff.NO_DIRECTOR
    parent = membership.parent_of(row)
    if parent is None or parent.id == row.id:
        return DirectorHandoff.NO_DIRECTOR
    address = staff_queue_key(parent.id)
    if sends or "review_notice" in entry:
        heading = delivery_heading(row.name, sends)
    else:
        heading = f"The session for {row.name} is not live."
    return send_director_handoff(address, heading, entry, receipt)


class HandoffCopy(Enum):
    ARRIVED = "the director has the copy"
    UNPROVED = "the relay wrote the copy, but no complete check proves its arrival or its loss"
    EXPIRED = "the arrival stayed unknown for the full retry period"
    ABSENT = "no written copy waits for proof"
    CLOSED = "the unit has the result, so the director needs no copy"


def recover_result_handoff(address: str, text: str, key: str, context: ResultContext) -> HandoffCopy:
    """Check the original relay and any retries that used a new key after queue acceptance."""
    states = read_key_states(require_readable=True)
    if result_closed(states, key):
        return HandoffCopy.CLOSED
    state = states.get(key)
    if state is None:
        return HandoffCopy.ABSENT
    keys = [key]
    if state.get("once_accepted") or state.get("once_confirmed"):
        keys.extend(candidate for candidate in states if candidate.startswith(key + ":"))
    if any(handoff_arrived(states[candidate], address, candidate, text) for candidate in keys):
        return HandoffCopy.ARRIVED
    if any(states[candidate].get("director_proof") == unknown_result_proof(candidate) for candidate in keys):
        return HandoffCopy.EXPIRED
    deadline = shared_deadline(time.monotonic() + delivery_timeout(), 3)
    for index, candidate in enumerate(keys):
        attempt = pending_deliveries(states[candidate]).get(address)
        if not attempt or "postmaster" not in attempt:
            continue
        claim = attempt["postmaster"]
        previous = Message(address, "send.py", "", text, candidate, stamp=UnavailableSender(), result_context=context)
        if claim["stage"] in ("reserved", "direct-relay-ready") and _owns_attempt(claim):
            # This process owns the claim and has not started the final write.
            cancel_unpublished_postmaster_claim(previous, claim["entry_id"])
            continue
        with operation_deadline.within(shared_deadline(deadline, len(keys) - index)):
            if recover_relay_body(previous, StableRecipient(address), (address,), operation_deadline.remaining(),
                                  retry_kept=True):
                return HandoffCopy.ARRIVED
    return unproved_handoff(address, text, keys)


def unknown_copy(started: str) -> HandoffCopy:
    """A copy with an unknown arrival gets checks only during one retry period after its start."""
    end = datetime.fromisoformat(started).timestamp() + conf.read("send").number("session_batch_minutes") * 60
    return HandoffCopy.EXPIRED if now().timestamp() >= end else HandoffCopy.UNPROVED


def unproved_handoff(address: str, text: str, keys: list[str]) -> HandoffCopy:
    """A complete check releases the claim of a lost copy. A claim that stays blocks a new copy."""
    states = read_key_states(require_readable=True)
    started = [at for key in keys if (at := handoff_unproved(states.get(key, {"last": {}}), address, text))]
    return unknown_copy(max(started, key=datetime.fromisoformat)) if started else HandoffCopy.ABSENT


def send_director_handoff(address: str, heading: str, entry: QueuedMessage, receipt: str) -> DirectorHandoff:
    text = director_text(entry, heading)
    key = "kept-handoff:" + receipt
    try:
        context = handoff_context(entry) if result_message(entry) else OrdinaryMessage.ORDINARY
        if entry["reason"] == RUN_RESULT:
            assert isinstance(context, dict)
            copy = recover_result_handoff(address, text, key, context)
            if copy in (HandoffCopy.ARRIVED, HandoffCopy.CLOSED):
                return DirectorHandoff.ACCEPTED
            if copy is HandoffCopy.UNPROVED:
                return DirectorHandoff.RETRY
            if copy is HandoffCopy.EXPIRED:
                return DirectorHandoff.UNKNOWN
            if once_accepted(key):
                if review_hold.kept_once(key):
                    return DirectorHandoff.ACCEPTED
                key += ":" + uuid.uuid4().hex
        options = parse(["--to", address, "--from", "send.py", "--text", text,
                         "--key", key, "--once-per-key"])
        if entry["reason"] == RUN_RESULT:
            options = options._replace(timeout=operation_deadline.remaining(options.timeout),
                                       sender_origin=RuntimeSender(UnavailableSender()))
        result = send(options._replace(kept_handoff=True, result_context=context))
    except (OSError, ValueError, staff.StaffRefused, RecipientResolutionFailed) as error:
        print(f"director handoff for {receipt}: {error}", file=sys.stderr)
        return DirectorHandoff.RETRY
    if entry["reason"] == RUN_RESULT:
        if director_accepted(result):
            return DirectorHandoff.ACCEPTED
        if result.outcome in ("queued", "kept") and queued_result_transport(entry):
            return DirectorHandoff.QUEUED
        return DirectorHandoff.UNKNOWN if DIRECTOR_COPY_UNKNOWN in result.detail else DirectorHandoff.RETRY
    if result.outcome in ("sent", "queued", "kept") or (
            result.outcome == "skipped" and is_once_accepted_skip(result.detail)):
        return DirectorHandoff.ACCEPTED
    return DirectorHandoff.RETRY


def batch_sources(messages: tuple[review_hold.ReviewMessage, ...]) -> list[ArrivalSource]:
    return [ArrivalSource(sender=item.sender, native=item.native_id, subject=_message_summary(item.text),
                          owner=staff_queue_key(item.sender_staff_id) if isinstance(item, review_hold.DirectorReviewMessage) else "",
                          receipt=item.message_id or text_hash(repr((item.sent, item.native_id, item.text))))
            for item in messages if not item.arrival_warning]


def arrival_sources(entries: list[QueuedMessage]) -> list[ArrivalSource]:
    """Keep each receipt when another group retries the message."""
    sources: list[ArrivalSource] = []
    for entry in entries:
        if entry.get("arrival_warning"):
            continue
        if "arrival_sources" in entry:
            sources.extend(entry["arrival_sources"])
            continue
        owner = ""
        if entry["reason"] == RUN_RESULT and "director_id" in entry:
            owner = staff_queue_key(entry["director_id"])
        elif "sender_staff_id" in entry:
            owner = staff_queue_key(entry["sender_staff_id"])
        assert "kept_id" in entry
        sources.append(ArrivalSource(sender=entry["from"], native=entry.get("sender_native_id", ""), owner=owner,
                                     receipt=entry["kept_id"], subject=_message_summary(entry["text"])))
    return sources


def arrival_reader(source: ArrivalSource, membership: staff.StaffSnapshot) -> str:
    native = source["native"]
    address = source["owner"] or reader_address(source["sender"], membership, native) or native
    if address.startswith((SESSION_PREFIX, CODEX_PREFIX)):
        member = membership.by_current_session(address.partition(":")[2])
        if member:
            return staff_queue_key(member.id)
    if address.startswith(STAFF_PREFIX):
        if membership.by_id(staff.StaffId(address.removeprefix(STAFF_PREFIX))) is None:
            return staff_queue_key(message_notice_holder(membership).id)
        return address
    return address if address.startswith((SESSION_PREFIX, CODEX_PREFIX)) else ""


def arrival_notice(address: str, receipt: str, warning: str, subject: str) -> Message:
    return Message(address, "send.py", "Delivery notice", warning + "\n" + subject,
                   "missing-recipient:arrival:" + receipt, once_per_key=True,
                   message_kind=review_hold.SessionMessageKind.ARRIVAL_WARNING)


def warn_sources(sources: list[ArrivalSource], target: str, warning: str) -> list[ArrivalSource]:
    """Save one warning for each sender. Return the senders without a saved warning."""
    failed: list[ArrivalSource] = []
    membership: staff.StaffSnapshot | None = None
    for source in sources:
        try:
            if membership is None:
                membership = staff.snapshot()
            if address := arrival_reader(source, membership):
                queue_arrival_notice(address, source, target, warning, membership)
        except (OSError, ValueError, staff.StaffRefused, RecipientResolutionFailed, RuntimeError) as error:
            failed.append(source)
            print(f"Cannot save the arrival notice for {source['sender']}. {error}", file=sys.stderr)
    return failed


def save_arrival_warnings(sources: list[ArrivalSource], target: str, warning: str, receipt: str, *, expired: bool) -> bool:
    """Give each warning to its sender, or to the notice reader at the retry limit. False asks for another try."""
    failed = warn_sources(sources, target, warning)
    if not failed:
        return True
    try:
        if record_notice_failure(receipt) < delivery_copy_limit() and not expired:
            return False
        membership = staff.snapshot()
        for source in failed:
            _ = keep_for_reader(target, source["sender"], warning + "\n" + source["subject"], "The sender did not get this warning.",
                                "arrival:" + source["receipt"], membership, context=OrdinaryMessage.ORDINARY)
    except (OSError, ValueError, staff.StaffRefused, RuntimeError) as error:
        print(f"Cannot give the arrival notice to the notice reader. {error}", file=sys.stderr)
        return False
    return True


def queue_arrival_notice(address: str, source: ArrivalSource, target: str, warning: str,
                         membership: staff.StaffSnapshot) -> None:
    notice = arrival_notice(address, source["receipt"], warning, source["subject"])
    enqueue(notice, "delivery notice", now(), recipient=StableRecipient(address),
            membership=membership, kept_after_busy=True, notice_targets=target)
    _ = review_hold.request_kept_delivery(staff.StaffId(address.removeprefix(STAFF_PREFIX)))


def failure_notice_key(entry: QueuedMessage) -> str:
    return entry.get("review_notice") or kept_attempt_key(entry)


def queue_delivery_notice(entry: QueuedMessage, membership: staff.StaffSnapshot, reason: str) -> None:
    """Give each notice its own receipt and retry budget before the original leaves the timer."""
    if "broadcast_notice" in entry:
        save_broadcast_failure(entry["to"], entry["from"], entry["text"], entry["broadcast_notice"])
        return
    target = entry["to"]
    director = membership.by_id(entry["director_id"]) if "director_id" in entry else None
    address = queued_reader(entry, membership)
    if director is not None or not address or address in (USER, target):
        _ = keep_for_reader(target, entry["from"], entry["text"], reason, failure_notice_key(entry), membership, director,
                            context=entry.get("result_context", OrdinaryMessage.ORDINARY))
        return
    text = f"not delivered: {target} {reason}"
    subject = entry["summary"].strip() or _message_summary(entry["text"])
    text += f"\nMessage: {subject}"
    if "peer_host" in entry:
        text += f"\nIf the peer refuses the transfer, recover the message from {queue_path(_saved_mailbox_key(entry))}"
    key = "missing-recipient:" + failure_notice_key(entry)
    if not once_accepted(key):
        notice = Message(address, "send.py", "Delivery notice", text, key, once_per_key=True)
        enqueue(notice, "delivery notice", now(), recipient=StableRecipient(address),
                membership=membership, kept_after_busy=True)
    _ = review_hold.request_kept_delivery(staff.StaffId(address.removeprefix(STAFF_PREFIX)))


def bounded_socket_fault(reason: str) -> bool:
    return ("no messaging socket" in reason or "EACCES" in reason or f"[Errno {errno.EACCES}]" in reason)


class RecipientPresence(Enum):
    UNRESOLVED = "live or unknown"
    PEER_UNAVAILABLE = "the peer did not answer"
    ABSENT = "absent on both machines"


@dataclass(frozen=True)
class AbsenceEvidence:
    local: roster.Roster
    peer: roster.Roster


def read_absence_evidence(membership: staff.StaffSnapshot) -> AbsenceEvidence:
    from scripts.message import roster

    return AbsenceEvidence(roster.roster(os.environ, roster.ThisMachine(), membership=membership),
                           roster.peer_roster(os.environ, roster.peer_authority(membership)))


class AbsenceCycle:
    """Only the absence checks in one release cycle share this read."""

    def __init__(self, reader: ThreadPoolExecutor) -> None:
        self._reader: ThreadPoolExecutor = reader
        self._lock: Lock = Lock()
        self._read: Future[AbsenceEvidence] | None = None

    def evidence(self, membership: staff.StaffSnapshot) -> AbsenceEvidence:
        # The reader has its own budget. A mailbox can stop waiting without cancelling the read.
        def read() -> AbsenceEvidence:
            with recipient_release_budget():
                return read_absence_evidence(membership)

        with self._lock:
            if self._read is None:
                self._read = self._reader.submit(read)
            job = self._read
        left = operation_deadline.remaining()
        return job.result(timeout=None if left == math.inf else left)


_absence_cycle: ContextVar[AbsenceCycle | None] = ContextVar("absence_cycle", default=None)


def recipient_presence(owner: str, session: str, membership: staff.StaffSnapshot) -> RecipientPresence:
    from scripts.message import roster

    if membership.completeness is not staff.StaffCompleteness.COMPLETE:
        return RecipientPresence.UNRESOLVED
    if session and not isinstance(sessions.session_liveness(session), sessions.SessionNotLive):
        return RecipientPresence.UNRESOLVED
    cycle = _absence_cycle.get()
    evidence = cycle.evidence(membership) if cycle else read_absence_evidence(membership)
    for observed in (evidence.local, evidence.peer):
        if observed is evidence.peer and observed.problems:
            return RecipientPresence.PEER_UNAVAILABLE
        if observed.problems or observed.row_anomalies:
            return RecipientPresence.UNRESOLVED
        for row in observed.entries:
            if (row.staff_address == owner or isinstance(row.session, roster.ClaudeSession) and row.session.session_id == session
                    or isinstance(row.thread, roster.CodexThread) and row.thread.thread_id == session
                    or isinstance(row.reach, roster.Messageable) and row.reach.address == owner):
                return RecipientPresence.UNRESOLVED
    return RecipientPresence.ABSENT


def sustained_absence(item: QueuedMessage, evidence: RecipientPresence) -> bool:
    """Count distinct timer checks. An unlock cannot replace the observation window."""
    key = kept_attempt_key(item)
    at = now().timestamp()
    span = conf.read("send").number("session_batch_minutes") * 60
    with key_states(require_readable=True) as states:
        state = states.setdefault(key, {"last": {}})
        if evidence is RecipientPresence.UNRESOLVED or state.get("absence_evidence") != evidence.name:
            _ = state.pop("absence_evidence", None)
            _ = state.pop("absence_start", None)
            _ = state.pop("absence_last", None)
            _ = state.pop("absence_checks", None)
        if evidence is RecipientPresence.UNRESOLVED:
            log_kept_locked(item, "absence", f"{evidence.name} checks=0")
            return False
        state["absence_evidence"] = evidence.name
        start = state.setdefault("absence_start", at)
        if "absence_last" not in state or at - state["absence_last"] >= min(60, span / 2):
            state["absence_last"] = at
            state["absence_checks"] = state.get("absence_checks", 0) + 1
        checks = state.get("absence_checks", 0)
        log_kept_locked(item, "absence", f"{evidence.name} checks={checks}")
        return at - start >= span and checks >= 3


def check_kept_batch(key: str, receipt: str, entry: QueuedMessage, at_limit: bool) -> bool | None:
    """Check earlier copies. Before the limit, the send checks the current claim."""
    states = read_key_states(require_readable=True)
    batch = states.get(key, {"last": {}})
    receipts = list(batch.get("kept_receipts", []))
    started = entry["time"]
    if initial := entry.get("initial_receipt"):
        receipts.insert(0, initial)
    if at_limit:
        current = states.get(receipt, {"last": {}})
        for attempt in pending_deliveries(current).values():
            claim = attempt.get("postmaster")
            if claim and claim["stage"] == "relay-unconfirmed" and "transcript_receipt" in claim:
                receipts.append(claim["transcript_receipt"])
                started = attempt["started"]
    final_scan = at_limit and receipt_scan_expired(started)
    deadline = shared_deadline(time.monotonic() + delivery_timeout(), 3)
    for index, saved in enumerate(receipts):
        if not at_limit and receipt_scan_expired(started if saved is initial else saved.get("sent_at", started)):
            continue
        with operation_deadline.within(shared_deadline(deadline, len(receipts) - index)):
            found = relay_transcript_received(saved)
        if found:
            record_once(receipt)
            review_hold.batch_event(STATE, key, "relay", saved["session"], entry_id=saved.get("delivery_id", ""))
            return True
    # A retry can cross the deadline between two scans. Always check the last interval.
    if final_scan:
        return False
    return None if at_limit and receipts else False


def save_result_attempt(entry: QueuedMessage, *, due: bool, attempt: str = "") -> None:
    """Save fallback work before transport or parking can interrupt the release."""
    path = queue_path(_saved_mailbox_key(entry))
    with locked():
        rows = result_rows_locked(path)
        for index, row in enumerate(rows):
            if not isinstance(row, ReadableQueueRow) or row.message.get("kept_id") != entry.get("kept_id"):
                continue
            saved = row.message
            if due and not director_pending(saved):
                return
            if not attempt or "duty_due" not in saved:
                saved["duty_due"] = due
                entry["duty_due"] = due
            if attempt:
                if previous := saved.get("handoff_attempt"):
                    saved["handoff_history"] = [*saved.get("handoff_history", [])[-2:], previous]
                saved["handoff_attempt"] = attempt
            rows[index] = _new_queue_row(saved)
            _rewrite_queue(path, rows)
            return


def give_result_to_duty(entry: QueuedMessage, reason: str, membership: staff.StaffSnapshot) -> Result:
    """The key of the result permits one notice."""
    return keep_for_reader(entry["to"], entry["from"], notice_body(entry), reason, kept_attempt_key(entry), membership,
                           context=required_result_context(entry))


def result_fallback(entry: QueuedMessage, reason: str) -> None:
    if entry.get("duty_due") is False:
        return
    if entry.get("after_stop"):
        if entry.get("duty_due"):
            save_result_attempt(entry, due=False)
        return
    if not entry.get("duty_due"):
        save_result_attempt(entry, due=True)
    try:
        saved = give_result_to_duty(entry, reason, staff.authority_snapshot())
        if isinstance(saved, ReaderNoticeRequested) or saved.outcome == "sent":
            save_result_attempt(entry, due=False)
    except (OSError, ValueError, staff.StaffRefused) as error:
        print(f"The duty reader still needs the result. {error}", file=sys.stderr)


def matches_result_body(entry: QueuedMessage, receipt: RelayTranscriptReceipt) -> bool:
    try:
        stamp = read_sender_stamp(entry.get("sender_native_id", "unavailable"))
        # The sender builds the header before it starts the relay.
        header = sent_line(datetime.fromisoformat(entry["time"]))
        if "sent_at" not in receipt:
            return False
        sent_at = receipt["sent_at"]
    except (ValueError, KeyError, OverflowError):
        return False
    message = Message(entry["to"], entry["from"], entry["summary"], entry["text"], entry["key"],
                      entry.get("shown_sender", entry["from"]), stamp=stamp, sent_header=header,
                      delivery_id=receipt.get("delivery_id", ""), urgent=entry.get("urgent", False),
                      review_batch=entry.get("review_batch", False))
    expected = relay_body_receipt(message, receipt["session"], sent_at)
    if "body_sha256" not in expected:
        raise KeyError("body_sha256")
    return receipt.get("body_sha256") == expected["body_sha256"]


def director_transport_received(entry: QueuedMessage) -> HandoffCopy:
    owner = _saved_mailbox_key(entry)
    attempt = entry.get("handoff_attempt")
    proof = result_proof(entry)
    states = read_key_states(require_readable=True)
    if states.get(kept_attempt_key(entry), {"last": {}}).get("director_proof") == proof:
        return HandoffCopy.ARRIVED
    if result_closed(states, entry["key"] or ""):
        return HandoffCopy.CLOSED
    unknown: HandoffCopy | None = None
    # Reserve time for a new submission even when an older sender saved a long history.
    deadline = shared_deadline(time.monotonic() + delivery_timeout(), 3)
    initial = entry.get("initial_receipt")
    original = entry["key"] or ""
    if initial is None and original.startswith((RESULT_HANDOFF, "director-attempt:peer:")):
        source_key = original
        if ":peer:" not in original:
            source_key = result_handoff_key(original)
        # The deadline or a busy lock can stop the check. The arrival then stays unknown.
        unknown = HandoffCopy.UNPROVED
        with operation_deadline.within(deadline), suppress(TimeoutError):
            copy = recover_result_handoff(director_address(entry), entry["text"], source_key, handoff_context(entry))
            if copy is HandoffCopy.ARRIVED:
                return copy
            unknown = copy if copy in (HandoffCopy.UNPROVED, HandoffCopy.EXPIRED) else None
    keys = [key for key in (attempt, *reversed(entry.get("handoff_history", [])))
            if key and key.startswith("director-attempt:" + proof + ":")]
    if initial and initial["session"] == entry.get("recipient_session") and matches_result_body(entry, initial):
        unknown = unknown_copy(initial.get("sent_at", entry["time"]))
        with operation_deadline.within(shared_deadline(deadline, len(keys) + 1)), suppress(TimeoutError):
            received = relay_transcript_received(initial, handoff=True)
            if received:
                return HandoffCopy.ARRIVED
            if received is False:
                unknown = None
    for index, key in enumerate(keys):
        if time.monotonic() >= deadline:
            break
        previous = Message(owner, entry["from"], entry["summary"], entry["text"], key,
                           entry.get("shown_sender", entry["from"]), result_context=handoff_context(entry),
                           stamp=read_sender_stamp(entry.get("sender_native_id", "unavailable")))
        with operation_deadline.within(shared_deadline(deadline, len(keys) - index)), suppress(TimeoutError):
            if recover_relay_body(previous, StableRecipient(owner), (owner,), operation_deadline.remaining(), retry_kept=True):
                return HandoffCopy.ARRIVED
    return unknown or unproved_handoff(owner, entry["text"], keys)


def confirm_result_transport(entry: QueuedMessage, *, arrived: bool) -> None:
    """Save the receipt of the director, or the end of the unknown state, before the transport row leaves its queue."""
    with locked():
        confirm_result_transport_locked(entry, arrived=arrived)


def confirm_result_transport_locked(entry: QueuedMessage, *, arrived: bool = True) -> None:
    states = read_key_states(require_readable=True)
    if arrived:
        states.setdefault(kept_attempt_key(entry), {"last": {}})["director_proof"] = result_proof(entry)
    original = entry["key"] or ""
    source_id, _, suffix = original.removeprefix(RESULT_HANDOFF).partition(":")
    if original.startswith(RESULT_HANDOFF) or original.startswith("director-attempt:") and suffix.startswith("peer:"):
        proof = (peer_result_proof(director_address(entry), original, entry["text"]) if arrived
                 else unknown_result_proof(original))
        states.setdefault(original, {"last": {}})["director_proof"] = proof
    write_key_states(states)
    for path in (STATE / "queue").glob("*.jsonl"):
        rows = _read_queue_rows(path)
        for index, row in enumerate(rows):
            if not isinstance(row, ReadableQueueRow):
                continue
            source = row.message
            if (source["reason"] != RUN_RESULT or source.get("kept_id") != source_id
                    or source.get("director_id") != director_address(entry).removeprefix(STAFF_PREFIX)):
                continue
            source["result_director_accepted"] = True
            source["director_delivery"] = "confirmed"
            source["director_proof"] = result_proof(source)
            source["duty_due"] = False
            if worker_result_unread(source):
                rows[index] = _new_queue_row(source)
            else:
                del rows[index]
            _rewrite_queue(path, rows)
            return


def record_notice_failure(key: str) -> int:
    with key_states(require_readable=True) as states:
        state = states.setdefault(key, {"last": {}})
        state["notice_failures"] = state.get("notice_failures", 0) + 1
        return state["notice_failures"]


def save_kept_arrival(entry: QueuedMessage | None, result: Result) -> None:
    """Save the warning of a sent message before its acceptance. Then a stop cannot lose the warning."""
    if entry is None or result.outcome != "sent" or not result.arrival_warning:
        return
    if receipt := entry.get("kept_receipt"):
        with key_states(require_readable=True) as states:
            states.setdefault(receipt, {"last": {}})["arrival"] = codex_daemon.encode_arrival(result.arrival)


def deliver_kept_group(member: KeptMember, paths: list[Path], entries: list[QueuedMessage], receipt: str,
                       tried: KeptTry | None = None) -> int:
    if not entries:
        return 0
    keys = [kept_attempt_key(item) for item in entries]
    owner = kept_owner(member)
    notice = is_delivery_notice(entries[0]["key"] or "")
    handoff = (entries[0]["key"] or "").startswith("kept-handoff:")
    limit = 1 if handoff else delivery_copy_limit()
    continue_worker_copies(member, entries)
    copies = delivery_copies(keys, owner)
    entry: QueuedMessage = entries[0]
    if result_transport(entry):
        copies = 0
    if entry.get("socket_reply"):
        copies += entry.get("prior_copies", 0)
    pending = False
    if len(entries) > 1:
        # A group keeps the retry status of its rows. The delivery limit counts submitted copies.
        group: UnkeyedMessage = {
            "turn_order": entry["turn_order"],
            "kept_after_busy": True,
            "to": owner, "stable_recipient": owner, "from": "send.py", "time": entry["time"],
            "summary": "Kept messages", "reason": entry["reason"], "key": None, "review_batch": True,
            "urgent": any(item.get("urgent") for item in entries), "kept_receipt": receipt,
            "text": f"{len(entries)} kept messages\n\n" + queued_text(entries),
        }
        entry = group
        states = read_key_states(require_readable=True)
        for item in entries:
            key = item["key"]
            if key and isinstance(kept_key_status(item, states.get(key, {"last": {}}),
                                                 (owner, SESSION_PREFIX + kept_session(member))),
                                  RepeatPending):
                pending = True
                break
    result = Result("pending", "The previous delivery is unconfirmed.")
    # A run after a stop has no pass to resume. Only the director can accept its result.
    worker_result = worker_result_unread(entry) and ("result_pass" in entry or
                     isinstance(member, staff.StaffRow) and base_kind(member.kind) == "worker")
    director_attempted = False
    # No director takes over the result of a stopped run, so a unit keeps its own tries.
    unit_only = needs_no_director(entry) and not worker_result
    unit_row = unit_result(entry, member)
    worker_expired = (entry["reason"] in (WORKER_UNCONFIRMED, RUN_RESULT) and not unit_only
                      and now().timestamp() >= entry.get("kept_notice_at", 0))
    initial = entry.get("initial_receipt")
    transport_copy = HandoffCopy.ABSENT
    confirmed = False
    if isinstance(receipt, AcceptedReceipt):
        confirmed = True
    elif keys[0].startswith("producer-batch:") and (initial is not None or copies):
        status = check_kept_batch(keys[0], receipt, entry, copies >= limit)
        if status is None:
            return EXIT["failed"]
        confirmed = status
    elif result_transport(entry):
        transport_copy = director_transport_received(entry)
        confirmed = transport_copy is HandoffCopy.ARRIVED
        if transport_copy not in (HandoffCopy.ARRIVED, HandoffCopy.CLOSED) and close_received_unit_result(entry):
            transport_copy = HandoffCopy.CLOSED
    elif "review_notice" in entry:
        confirmed = queued_review_arrived(entry)
    elif initial is not None:
        with operation_deadline.within(shared_deadline(math.inf, 3)):
            confirmed = bool(relay_transcript_received(initial))
    if isinstance(receipt, AcceptedReceipt):
        # An earlier try sent the message and could not save the warning.
        saved = read_key_states(require_readable=True).get(receipt, {"last": {}})
        result = Result("sent", ONCE_ACCEPTED, arrival=codex_daemon.decode_arrival(saved.get("arrival")))
    elif confirmed:
        result = Result("sent", "The recipient transcript confirms the original relay message.")
    elif initial is not None and initial.get("wait_for_resume") and copies == 1 and not receipt_scan_expired(entry["time"]):
        # The release timer checks again. A large session can take minutes to resume.
        return EXIT["failed"]
    elif owner == staff_queue_key(PENDING_READER) and (entry["key"] or "").startswith(BROADCAST_RECOVERY):
        result = recover_broadcast_notice(entry)
        if result.outcome == "retry":
            return EXIT["failed"]
    elif owner == staff_queue_key(PENDING_READER):
        membership = staff.authority_snapshot()
        target = entry["summary"]
        try:
            reader, role = notice_reader(membership, target)
        except staff.StaffRefused:
            return EXIT["failed"]
        key = f"missing-recipient:{role}:" + (entry["key"] or "").removeprefix("missing-recipient:pending:")
        result = queue_reader_notice(reader, membership, key, target, entry["from"], entry["reason"], entry["text"])
    elif transport_copy is HandoffCopy.CLOSED:
        result = Result("sent", "The unit already has the result.")
    elif transport_copy is HandoffCopy.UNPROVED:
        result = Result("retry", POSTMASTER_UNCONFIRMED)
    elif transport_copy is HandoffCopy.EXPIRED:
        result = Result("retry", DIRECTOR_COPY_UNKNOWN)
    elif result_transport(entry):
        attempt = "director-attempt:" + result_proof(entry) + ":" + uuid.uuid4().hex
        save_result_attempt(entry, due=not entry.get("after_stop"), attempt=attempt)
        try:
            result = send_kept(entry, attempt)
        except (OSError, ValueError, staff.StaffRefused, RecipientResolutionFailed) as error:
            result = Result("retry", str(error))
    elif entry.get("result_director_accepted") and not active_kept(entry):
        result = Result("sent", "No director copy is due.")
    elif unit_row and (director_pending(entry) or copies >= limit) and kept_copy_arrived(entry, receipt):
        result = ConfirmedKeptDelivery("skipped", ONCE_ACCEPTED)
    elif director_pending(entry) and (not active_kept(entry) or not worker_result or worker_expired
                                     or copies >= limit or isinstance(member, RemovedStaffMailbox)):
        result = Result("retry", "The director has not accepted the result.")
    elif entry.get("after_stop"):
        result = Result("retry", "The worker pass stopped before the result was ready.")
    elif worker_expired:
        result = Result("retry", "The worker prompt reached its retry deadline.")
    elif entry.get("socket_reply") and now() >= datetime.fromisoformat(entry["time"]) + timedelta(minutes=15):
        result = Result("pending", "The reply reached the 15-minute limit.")
    elif isinstance(member, RemovedStaffMailbox):
        if member.completeness is not staff.StaffCompleteness.COMPLETE:
            for item in entries:
                _ = sustained_absence(item, RecipientPresence.UNRESOLVED)
            return EXIT["failed"]
        result = KeptRecipientOffline("retry", "the staff row no longer exists")
    elif copies < limit and not pending:
        try:
            entry["prior_copies"] = copies
            if worker_result:
                if isinstance(member, staff.StaffRow) and base_kind(member.kind) == "worker":
                    if (director_pending(entry) and not queued_result_transport(entry)
                            and (entry.get("resume_failure") or not entry.get("result_escalated"))):
                        director_attempted = True
                        _ = hand_off_kept(member, entry, receipt, copies)
                    result = send_worker_result(member, entry, receipt)
            else:
                result = send_kept(entry, receipt)
        except (OSError, ValueError, staff.StaffRefused, RecipientResolutionFailed) as error:
            if worker_result:
                print(f"Worker result for {owner} remains queued: {error}", file=sys.stderr)
            result = Result("retry", str(error))
        if initial is not None and "review_notice" not in entry:
            due = entry.copy()
            due["kept_notice_at"] = now().timestamp()
            succeeded = result.outcome == "sent" or (result.outcome == "skipped" and is_once_accepted_skip(result.detail))
            if report_late_kept(member, [due], succeeded=succeeded) is not None:
                assert "kept_id" in entry
                key = "group-delay:" + (entry.get("review_notice") or entry["kept_id"])
                _ = archive_failed_message(entry["to"], entry["from"], entry["text"],
                                           "The delay notice needs a reader.", key, context=entry.get("result_context", OrdinaryMessage.ORDINARY))
                record_once(key)
    if tried is not None:
        tried.reason = f"{result.outcome}: {result.detail}"
    accepted = result.outcome in ("sent", "kept", "queued") or (
        result.outcome == "skipped" and is_once_accepted_skip(result.detail))
    unit_received = unit_row and accepted and (result.outcome == "skipped" or director_accepted(result))
    event = "kept" if initial is not None and result.outcome in ("kept", "queued") else "delivered"
    park = False
    absent_session = ""
    not_arrived = ""
    if ("review_notice" in entry and result.outcome in ("queued", "kept")
            and not isinstance(result, (PauseHandoff, BatchHandoff)) and not result.detail.startswith(DURABLE_ACCEPTANCE)):
        not_arrived = result.detail or "The recipient did not confirm delivery."
    if result_transport(entry):
        ended = DIRECTOR_COPY_UNKNOWN in result.detail and end_unknown_handoff(member, entry)
        if ended:
            event = "removed"
        elif not director_accepted(result):
            result_fallback(entry, result.detail)
            return EXIT["failed"]
        confirm_result_transport(entry, arrived=not ended)
        if entry.get("duty_due"):
            save_result_attempt(entry, due=False)
        accepted = True
    if worker_result and result.outcome in ("kept", "queued"):
        accepted = False
    worker_consumed = worker_result and accepted and active_kept(entry)
    director_requested = False
    if worker_result and not active_kept(entry) and entry.get("result_director_accepted"):
        park = True
        event = "parked"
    elif worker_consumed and director_pending(entry):
        # Keep the consumed source until the director confirms delivery.
        if queued_result_transport(entry) and (director := entry.get("director_id")):
            director_requested = review_hold.request_kept_delivery(director)
        park = True
        event = "parked"
    elif worker_result and isinstance(result, CanceledRunResult) and entry.get("result_director_accepted"):
        accepted = True
        event = "removed"
        if needs_no_director(entry):
            _ = give_result_to_duty(entry, result.detail, staff.authority_snapshot())
    elif not accepted and entry["reason"] == RUN_RESULT:
        if isinstance(result, (UncertainRelayDelivery, WorkerMessageUnconfirmed)):
            # A worker can read the queue immediately after the last copy.
            if copies + 1 >= limit and not save_director_delivery(entry, accepted=False):
                return EXIT["failed"]
            copies = record_copy(keys, owner)
        if not worker_expired and copies < limit and not isinstance(member, RemovedStaffMailbox):
            if worker_result and active_kept(entry) or not director_pending(entry):
                return EXIT["failed"]
        # A worker can resume a parked copy. The director retry survives parking.
        park = worker_result
        event = "parked" if park else "removed"
        if needs_no_director(entry):
            # Tell the duty before the row changes. If the notice fails, the next try repeats it.
            _ = give_result_to_duty(entry, result.detail, staff.authority_snapshot())
        if not entry.get("result_director_accepted"):
            try:
                if queued_result_transport(entry):
                    outcome = DirectorHandoff.QUEUED
                elif director_attempted:
                    outcome = DirectorHandoff.RETRY
                else:
                    outcome = hand_off_kept(member, entry, receipt, copies)
                if outcome is DirectorHandoff.ACCEPTED and not entry.get("result_director_accepted"):
                    if not save_director_delivery(entry, accepted=True):
                        return EXIT["failed"]
                if outcome is DirectorHandoff.UNKNOWN:
                    result = result._replace(detail=DIRECTOR_COPY_UNKNOWN)
                elif outcome in (DirectorHandoff.ACCEPTED, DirectorHandoff.QUEUED):
                    event = "handoff"
                    if outcome is DirectorHandoff.QUEUED:
                        director = entry.get("director_id")
                        if not director or not review_hold.request_kept_delivery(director):
                            return EXIT["failed"]
                        director_requested = True
                        park = True
                else:
                    if (active_kept(entry) or entry.get("duty_due")) and not entry.get("after_stop"):
                        result_fallback(entry, result.detail)
                    if not park or not active_kept(entry) or (worker_expired and "result_pass" not in entry):
                        return EXIT["failed"]
            except staff.StaffUnreadable as error:
                print(f"Worker result for {owner} remains queued: {error}", file=sys.stderr)
                return EXIT["failed"]
        accepted = True
    elif not accepted and entry.get("socket_reply"):
        if copies < limit and isinstance(result, (UncertainRelayDelivery, WorkerMessageUnconfirmed)):
            _ = record_copy(keys, owner)
            copies += 1
        if copies < limit and now() < datetime.fromisoformat(entry["time"]) + timedelta(minutes=15):
            return EXIT["failed"]
        assert "kept_id" in entry
        archive = STATE / "undelivered-replies" / (entry["kept_id"] + ".jsonl")
        _write_queue(archive, [_new_queue_row(entry)])
        _reply_notice(entry, "reached the reply delivery limit" if copies >= limit else "reached the 15-minute reply limit")
        accepted = True
        event = "parked"
    elif notice and not accepted:
        if copies < limit and isinstance(result, (UncertainRelayDelivery, WorkerMessageUnconfirmed)):
            copies = record_copy(keys, owner)
        # A refusal can trigger escalation, but it cannot use a transport copy.
        failures = record_notice_failure(keys[0])
        if copies < limit and failures < limit and now().timestamp() < entry.get("kept_notice_at", 0):
            return EXIT["failed"]
        notice_key = entry["key"] or ""
        if (copies < limit and notice_key.startswith("missing-recipient:owner:")
                and (copies or result.outcome == "pending")):
            return EXIT["failed"]
        if notice_key.startswith("group-delay:"):
            _ = keep_for_reader(entry["to"], entry["from"], entry["text"], result.detail,
                                notice_key, staff.authority_snapshot(),
                                context=entry.get("result_context", OrdinaryMessage.ORDINARY))
        elif notice_key.startswith("missing-recipient:director:"):
            _ = keep_for_reader(entry["to"], entry["from"], entry["text"], result.detail,
                                notice_key.removeprefix("missing-recipient:director:"), staff.authority_snapshot(),
                                context=entry.get("result_context", OrdinaryMessage.ORDINARY))
        elif notice_key.startswith("missing-recipient:owner:") and not copies and result.outcome != "pending":
            # Escalate a refused owner notice once. The alternate cannot start another escalation.
            membership = staff.authority_snapshot()
            try:
                alternate = second_notice_reader(membership, owner, entry.get("notice_targets", ""))
            except staff.StaffRefused:
                return EXIT["failed"]
            if alternate is not None:
                alternate_key = "missing-recipient:alternate:" + notice_key.removeprefix("missing-recipient:owner:")
                _ = queue_reader_notice(alternate, membership, alternate_key, owner, entry["from"], result.detail, entry["text"])
        park = not isinstance(result, (UncertainRelayDelivery, WorkerMessageUnconfirmed)) and result.outcome != "pending"
        if not notice_key.startswith(READER_NOTICES):
            # This notice was for a sender. No receipt proves that the sender has it.
            _ = keep_for_reader(entry["to"], entry["from"], entry["text"], result.detail,
                                notice_key.removeprefix("missing-recipient:"), staff.authority_snapshot(),
                                context=entry.get("result_context", OrdinaryMessage.ORDINARY))
        accepted = park
    elif not accepted and isinstance(result, (KeptLookupMiss, RecipientNotReached)) and bounded_socket_fault(result.detail):
        for item in entries:
            _ = sustained_absence(item, RecipientPresence.UNRESOLVED)
        membership = staff.authority_snapshot()
        if membership.completeness is not staff.StaffCompleteness.COMPLETE:
            return EXIT["failed"]
        with key_states(require_readable=True) as states:
            for key in keys:
                state = states.setdefault(key, {"last": {}})
                state["socket_failures"] = state.get("socket_failures", 0) + 1
            exhausted_socket = all(states[key].get("socket_failures", 0) >= limit for key in keys)
        if not exhausted_socket:
            return EXIT["failed"]
        not_arrived = "has no usable messaging socket"
        for item in entries:
            queue_delivery_notice(item, membership, not_arrived)
        park = accepted = True
    elif (isinstance(result, (KeptLookupMiss, KeptRecipientOffline))
          or isinstance(member, PeerMailbox) and entry["to"].startswith(STAFF_PREFIX)
          and result.outcome in ("retry", "failed", "absent", "closed")
          and not isinstance(result, (UncertainRelayDelivery, WorkerMessageUnconfirmed, DeliveryLimitReached))):
        membership = staff.authority_snapshot()
        target = entry["to"] if isinstance(member, PeerMailbox) else owner
        staff_target = target.startswith(STAFF_PREFIX)
        if staff_target:
            current = membership.by_id(staff.StaffId(target.removeprefix(STAFF_PREFIX)))
            session = str(current.current_session) if current else entries[0].get("recipient_session", "")
        else:
            session = target.partition(":")[2] if target.startswith((SESSION_PREFIX, CODEX_PREFIX)) else ""
            current = (membership.session_member(session) if target.startswith(SESSION_PREFIX)
                       else membership.by_current_session(session) if session else None)
        stopped_worker = (isinstance(result, KeptRecipientOffline) and current is not None
                          and base_kind(current.kind) == "worker")
        # A stopped worker still has a roster entry. The director takes the message below.
        if not stopped_worker:
            complete = membership.completeness is staff.StaffCompleteness.COMPLETE
            removed = staff_target and current is None and complete
            unknown_session = removed and not session
            presence = RecipientPresence.UNRESOLVED
            if current is None and session and (not staff_target or membership.by_current_session(session) is None):
                presence = recipient_presence(target, session, membership)
            if not removed and presence is RecipientPresence.PEER_UNAVAILABLE:
                presence = RecipientPresence.UNRESOLVED
            confirmed = presence is RecipientPresence.ABSENT
            checks = [sustained_absence(item, presence) for item in entries]
            if not unknown_session and not all(checks):
                return EXIT["failed"]
            reason = "no longer exists" if confirmed else "has no current staff record"
            not_arrived = reason
            if confirmed and owner.startswith(SESSION_PREFIX):
                absent_session = f"{owner} {reason}"
            for item in entries:
                queue_delivery_notice(item, membership, reason)
            park = True
            accepted = True
    elif not accepted:
        for item in entries:
            _ = sustained_absence(item, RecipientPresence.UNRESOLVED)
    if not accepted and not notice:
        print(f"deliver-kept: {receipt}: {result.outcome}: {result.detail}", file=sys.stderr)
        if (prior_copies := entry.get("prior_copies", 0)) > copies and (initial is not None or "review_notice" in entry):
            copies = prior_copies
        elif isinstance(result, (UncertainRelayDelivery, WorkerMessageUnconfirmed)):
            copies = record_copy(keys, owner)
        if isinstance(result, DeliveryLimitReached):
            copies = limit
        if copies >= limit and keys[0].startswith("producer-batch:") and isinstance(result, UncertainRelayDelivery):
            # The next turn checks the last claim without another submission.
            return EXIT["failed"]
        exhausted = copies >= limit or worker_expired
        if not exhausted and ("review_notice" in entry or not isinstance(result, KeptRecipientOffline)):
            return EXIT["failed"]
        if "review_notice" in entry:
            if review_alert(member, entry, copies) is DirectorHandoff.RETRY:
                return EXIT["failed"]
            accepted = True
            event = "handoff"
        elif not keys[0].startswith("producer-batch:") and not handoff:
            parent = hand_off_kept(member, entry, entry.get("review_notice", receipt), copies if exhausted else 0)
            if parent is DirectorHandoff.RETRY:
                if now().timestamp() < min(item.get("kept_notice_at", 0) for item in entries):
                    return EXIT["failed"]
                result = Result("failed", f"The director did not accept the message. {result.detail}")
            accepted = parent is DirectorHandoff.ACCEPTED
            event = "handoff"
        if not accepted or any("review_notice" in item for item in entries):
            not_arrived = ("Delivery copy limit reached. " if copies >= limit else "") + (
                result.detail or "The recipient did not confirm delivery.")
        if not accepted:
            membership = staff.authority_snapshot()
            for item in entries:
                if "broadcast_notice" in item:
                    queue_delivery_notice(item, membership, result.detail)
                    park = True
                    continue
                saved = keep_for_reader(item["to"], item["from"], item["text"], result.detail,
                                        failure_notice_key(item), membership, context=item.get("result_context", OrdinaryMessage.ORDINARY))
                if saved.outcome == "failed":
                    park = True
            # The reader receives separate notices. Preserve the rows of an unconfirmed group at the copy limit.
            accepted = park or len(entries) == 1 or copies < limit
            event = "parked" if park else "kept"
    retry_notice = worker_consumed and director_pending(entry) and not director_requested
    if accepted and result.outcome in ("sent", "skipped"):
        if result.outcome == "skipped" and not result.arrival_warning:
            # An earlier try sent the message and stopped before it saved the warning.
            saved = read_key_states(require_readable=True).get(receipt, {"last": {}})
            result = result._replace(arrival=codex_daemon.decode_arrival(saved.get("arrival")))
        if warning := result.arrival_warning:
            print(warning, file=sys.stderr)
            # The row stays until each sender has the warning.
            expired = now().timestamp() >= min(item.get("kept_notice_at", math.inf) for item in entries)
            if not save_arrival_warnings(arrival_sources(entries), owner, warning, receipt, expired=expired):
                return EXIT["failed"]
            with key_states(require_readable=True) as states:
                _ = states.get(receipt, {"last": {}}).pop("arrival", None)
    with locked():
        # The timer can replace the row while the parent accepts the alert.
        ids = {item["kept_id"] for item in entries if "kept_id" in item}
        if accepted and "review_notice" in entry:
            for path in dict.fromkeys([*paths, *queue_path(owner).parent.glob("*.jsonl")]):
                current = next((row.message for row in result_rows_locked(path) if isinstance(row, ReadableQueueRow)
                                and row.message.get("review_notice") == entry["review_notice"]), None)
                if current is not None and "kept_id" in current:
                    entries = [current]
                    ids.add(current["kept_id"])
                    if path not in paths:
                        paths.append(path)
                    break
        # An exhausted group keeps its inactive rows, but no copy waits for delivery.
        if (accepted or len(entries) > 1) and not (worker_result and park or entry.get("socket_reply") and event == "parked"):
            settle_queue_waits_locked(entries, member if isinstance(member, staff.StaffRow) else None,
                                      not_arrived=not_arrived, copies_exhausted=copies >= limit)
        # An arrival warning tells that no Codex client is known to show the text.
        # A plain skip is no proof: a hold also accepts the receipt.
        if result.outcome == "sent" and not result.arrival_warning or isinstance(result, ConfirmedKeptDelivery):
            mark_notices_delivered_locked(entries)
        pending_turns: set[str] = set()
        claims = kept_claim(owner)
        for path in paths:
            remaining: list[QueueRow] = []
            finished: list[QueuedMessage] = []
            for row in result_rows_locked(path):
                if not isinstance(row, ReadableQueueRow) or row.message.get("kept_id", "") not in ids:
                    remaining.append(row)
                    continue
                if worker_consumed and director_pending(row.message):
                    row.message["worker_delivery"] = "consumed"
                    park = True
                if unit_received:
                    close_unit_result_locked(row.message)
                    finished.append(row.message.copy())
                    continue
                if row.message["reason"] == RUN_RESULT and row.message.get("duty_due"):
                    if worker_consumed:
                        row.message["worker_delivery"] = "consumed"
                    park = True
                    retry_notice = True
                if not park and row.message.get("director_delivery") == "pending" and not result_transport(row.message):
                    # A concurrent finisher can require a director copy during worker delivery.
                    # The timer can stop the tries at the same time.
                    return EXIT["failed"]
                finished.append(row.message.copy())
                if park:
                    if absent_session and row.message["reason"].startswith("no live session answers to "):
                        row.message["reason"] = absent_session
                    _ = row.message.pop("kept_after_busy", None)
                    if worker_result or unit_row:
                        # A late proof of this copy can still end the result.
                        row.message["kept_receipt"] = receipt
                    else:
                        _ = row.message.pop("kept_receipt", None)
                    if not row.message.get("after_stop") or not director_pending(row.message):
                        _ = row.message.pop("kept_notice_at", None)
                    if row.message.get("duty_due") or (director_pending(row.message) and not director_requested):
                        row_id = required_kept_id(row.message)
                        pending_turns.add("turn:" + row_id)
                        pending_turns.add("retry:" + row_id)
                    elif director_requested:
                        row.message["turn_order"] = claimed_turn(claims.get("turn:" + required_kept_id(row.message)))
                    remaining.append(_new_queue_row(row.message))
                elif not accepted:
                    row.message["delivered_unconfirmed"] = True
                    row.message["reason"] = "delivered-unconfirmed"
                    remaining.append(_new_queue_row(row.message))
            _rewrite_queue(path, remaining)
            for item in finished:
                row_event = "parked" if park and not worker_result else event if accepted else "delivered-unconfirmed"
                if row_event == "delivered" and "review_notice" in item and result.outcome in ("kept", "queued"):
                    row_event = "kept"
                log_kept_locked(item, row_event, result.detail)
        sync_folder(paths[0].parent)
        remaining_claims = {key: value for key, value in claims.items()
                            if key in pending_turns or key.removeprefix("turn:").removeprefix("retry:") not in ids}
        if remaining_claims:
            write_atomic(kept_claim_path(owner), json.dumps(remaining_claims))
        else:
            kept_claim_path(owner).unlink(missing_ok=True)
        if not ((worker_result or unit_row) and park):
            _forget_kept_receipts_locked([receipt, *(key for key in keys if key.startswith("kept-attempt:"))])
            if worker_expired and not_arrived and "review_notice" in entry and copies < limit:
                # The next copy of the same notice continues this count.
                states = read_key_states()
                states[kept_attempt_key(entry)] = {"last": {}, "delivery_copies": {owner: copies}}
                write_key_states(states)
    if retry_notice:
        return EXIT["failed"]
    if park and worker_result and event != "handoff" and not entry.get("result_director_accepted"):
        # The first director retry now owns the parked row. Later failures use the release backoff.
        identity = staff.StaffId(owner.removeprefix(STAFF_PREFIX))
        if not review_hold.start_kept_delivery(identity, timer=True):
            return EXIT["failed"]
    if park and worker_result and entry.get("result_pass") and isinstance(member, staff.StaffRow):
        # The pass can end before the director receives the result.
        reconcile_run_results(member.id)
    return 0


def needs_session_retry(row: QueueRow) -> bool:
    if not isinstance(row, ReadableQueueRow):
        return False
    entry = row.message
    return ("kept_after_busy" not in entry and not entry.get("delivered_unconfirmed")
            and _saved_mailbox_key(entry).startswith(SESSION_PREFIX)
            and entry["reason"].startswith("no live session answers to "))


def restore_session_retries(path: Path) -> list[QueueRow]:
    """Read again under the lock so a scan cannot replace a concurrent send."""
    delay = conf.read("send").number("session_batch_minutes") * 60
    with locked():
        rows = _read_queue_rows(path)
        for index, row in enumerate(rows):
            if not isinstance(row, ReadableQueueRow) or not needs_session_retry(row):
                continue
            entry = row.message
            entry["kept_notice_at"] = datetime.fromisoformat(entry["time"]).timestamp() + delay
            entry["kept_after_busy"] = True
            if "kept_id" not in entry:
                entry["kept_id"] = uuid.uuid4().hex
            rows[index] = _new_queue_row(entry)
        _rewrite_queue(path, rows)
        return rows


def restore_kept_notices(mailboxes: set[staff.StaffId] | None = None, *,
                         socket_mailboxes: set[staff.StaffId] | None = None,
                         result_mailboxes: set[staff.StaffId] | None = None,
                         retained_results: set[Path] | None = None) -> dict[staff.StaffId, float]:
    """Restore the earliest saved deadline for each mailbox, even without a release request."""
    notices: dict[staff.StaffId, float] = {}
    for path in (STATE / "queue").glob("*.jsonl"):
        try:
            rows = _read_queue_rows(path, claims_needed=result_mailboxes is None)
            if result_mailboxes is None and any(isinstance(row, ReadableQueueRow) and result_message(row.message) for row in rows):
                with locked():
                    rows = result_rows_locked(path)
            if result_mailboxes is None and any(map(needs_session_retry, rows)):
                rows = restore_session_retries(path)
        except (OSError, ValueError) as error:
            report_release_error(path.name, f"kept notice scan: {path}: {error}")
            continue
        for row in rows:
            if not isinstance(row, ReadableQueueRow):
                continue
            if result_mailboxes is not None:
                if not result_message(row.message):
                    continue
                prepare_result(row.message)
                if retained_results is not None and (accepted_and_parked(row.message) or can_end_by_notice(row.message)):
                    retained_results.add(path)
            if not needs_release(row.message) and not parked_peer(row.message):
                continue
            owner = _saved_mailbox_key(row.message)
            if not owner.startswith((STAFF_PREFIX, SESSION_PREFIX, CODEX_PREFIX, "peer:")):
                continue
            identity = staff.StaffId(owner.removeprefix(STAFF_PREFIX))
            if result_mailboxes is not None:
                result_mailboxes.add(identity)
                continue
            if mailboxes is not None:
                mailboxes.add(identity)
            if socket_mailboxes is not None and row.message.get("socket_reply"):
                socket_mailboxes.add(identity)
            if row.message.get("after_stop") and not director_pending(row.message):
                continue
            deadline = row.message.get("kept_notice_at")
            if deadline is None or row.message.get("result_escalated") or is_delivery_notice(row.message["key"] or ""):
                continue
            notices[identity] = min(notices.get(identity, deadline), deadline)
    return notices


@dataclass(frozen=True, kw_only=True)
class StoppedResultNotice(Message):
    result: QueuedMessage

    def still_due_locked(self) -> bool:
        # Check the current row and the receipt under the same lock as the notice write.
        states = read_key_states(require_readable=True)
        if delay_notice_attempted(states.get(self.key or "", {"last": {}})):
            return False
        path = queue_path(_saved_mailbox_key(self.result))
        for row in result_rows_locked(path):
            if isinstance(row, ReadableQueueRow) and row.message.get("kept_id") == required_kept_id(self.result):
                saved = row.message
                proof = states.get(kept_attempt_key(saved), {"last": {}}).get("director_proof")
                return director_pending(saved) and proof != result_proof(saved)
        return False


def queue_stopped_notice(entry: QueuedMessage, key: str, membership: staff.StaffSnapshot) -> None:
    reader = message_notice_holder(membership)
    address = staff_queue_key(reader.id)
    lines = (entry.get("result_details", "") + "\n" + entry["text"]).splitlines()
    run = next((line for line in lines if line.startswith("Detached run: ")), "Detached run: unavailable")
    log = next((line for line in lines if line.startswith("Log: ")), "Log: unavailable")
    if result_transport(entry):
        director = entry["to"]
        heading = entry["text"].partition("\n")[0]
        worker = (heading.removeprefix("The pass for ").removesuffix(" stopped before this result was ready.")
                  if heading.startswith("The pass for ") else "unavailable")
    else:
        director = entry.get("director_id", "unavailable")
        worker = entry["to"]
    text = (f"{run}\nWorker: {worker}\nDirector: {director}\n"
            f"The pass stopped. The director did not accept the result by the deadline.\n{log}")
    notice = StoppedResultNotice(address, "send.py", "Delivery notice", text, key, once_per_key=True, result=entry)
    enqueue(notice, "delivery notice", now(), recipient=StableRecipient(address), membership=membership,
            kept_after_busy=True, notice_targets=entry["to"])
    _ = review_hold.request_kept_delivery(reader.id)


def check_kept_notices(member: KeptMember) -> float | None:
    owner = kept_owner(member)
    entries = [row.message for path in (STATE / "queue").glob("*.jsonl") for row in _read_queue_rows(path)
               if isinstance(row, ReadableQueueRow) and (active_kept(row.message)
                   or row.message.get("after_stop") and director_pending(row.message))
               and _saved_mailbox_key(row.message) == owner]
    return report_late_kept(member, entries)


def report_late_kept(member: KeptMember, entries: list[QueuedMessage], *, succeeded: bool = False) -> float | None:
    """Return the next notice time so a busy lock cannot suppress a notice."""
    if not entries:
        return None
    at = now().timestamp()
    due: list[float] = []
    states = read_key_states(require_readable=True)
    for entry in entries:
        stopped = bool(entry.get("after_stop"))
        if stopped and not director_pending(entry) or isinstance(member, RemovedStaffMailbox) and not stopped:
            continue
        deadline = entry.get("kept_notice_at")
        if deadline is None or entry.get("result_escalated") or is_delivery_notice(entry["key"] or ""):
            continue
        if time.monotonic() >= worker_lifecycle.effective_deadline():
            # The next worker reads the remaining deadlines from the queue.
            return min(deadline, at)
        try:
            receipt = entry.get("review_notice") or entry.get("kept_id") or entry.get("kept_receipt")
            if not receipt:
                continue
            if stopped and result_transport(entry) and (entry["key"] or "").startswith(RESULT_HANDOFF):
                receipt = (entry["key"] or "").removeprefix(RESULT_HANDOFF).partition(":")[0]
            notice_key = "group-delay:" + receipt
            notice_keys = (notice_key,) if "initial_receipt" in entry else (notice_key, entry.get("kept_receipt", ""))
            if "review_notice" not in entry and any((state := states.get(key)) and delay_notice_attempted(state) for key in notice_keys):
                continue
            if deadline > at:
                due.append(deadline)
                continue
            try:
                membership = staff.authority_snapshot()
            except staff.StaffUnreadable as error:
                report_result_staff_error(entry, error)
                raise
            if "review_notice" in entry:
                if once_accepted("kept-handoff:" + receipt):
                    if not review_delay(states, receipt):
                        record_once(notice_key)
                    continue
                if queued_review_arrived(entry):
                    continue
                if not review_delay(states, receipt):
                    record_once(notice_key)
                copies = delivery_copies([kept_attempt_key(entry)], kept_owner(member))
                if review_alert(member, entry, copies) is DirectorHandoff.RETRY:
                    due.append(deadline)
                continue
            if stopped:
                queue_stopped_notice(entry, notice_key, membership)
                continue
            if "broadcast_notice" in entry:
                queue_delivery_notice(entry, membership, "The retry deadline passed.")
                record_once(notice_key)
                continue
            receiver = member.name if isinstance(member, staff.StaffRow) else member.address
            reason = "The retry deadline passed."
            if isinstance(member, ConversationRecipient):
                receiver = f"{receiver} (message {receipt})"
                reason = f"The retry deadline passed for message {receipt}."
            if entry.get("review_batch") and "notice_targets" in entry and "initial_receipt" not in entry:
                missing = False
                for target in entry["notice_targets"].split():
                    if not target.startswith(STAFF_PREFIX) or membership.by_id(staff.StaffId(target.removeprefix(STAFF_PREFIX))) is None:
                        missing = True
                    else:
                        send_delay_notice(target, receiver, entry["text"], f"{notice_key}:{target}")
                if missing:
                    _ = keep_for_reader(entry["to"], entry["from"], entry["text"], reason,
                                        failure_notice_key(entry), membership,
                                        context=entry.get("result_context", OrdinaryMessage.ORDINARY))
                record_once(notice_key)
                continue
            address = queued_reader(entry, membership)
            if not address and "initial_receipt" in entry:
                native = entry.get("sender_native_id", "")
                address = native if native.startswith((SESSION_PREFIX, CODEX_PREFIX)) else ""
            if not address:
                notice = keep_for_reader(entry["to"], entry["from"], notice_body(entry), reason,
                                         failure_notice_key(entry), membership, context=entry.get("result_context", OrdinaryMessage.ORDINARY))
                if entry["reason"] != RUN_RESULT or isinstance(notice, ReaderNoticeRequested):
                    record_once(notice_key)
                else:
                    due.append(deadline)
                continue
            try:
                if "initial_receipt" not in entry:
                    send_delay_notice(address, receiver, entry["text"], notice_key)
                    continue
                try:
                    if operation_deadline.remaining() <= 1:
                        raise TimeoutError("The retry used the notice budget.")
                    with operation_deadline.within(worker_lifecycle.effective_deadline() - 1):
                        send_delay_notice(address, receiver, entry["text"], notice_key, succeeded=succeeded)
                except TimeoutError:
                    # A busy lock says nothing about the sender. Its mailbox keeps the notice for a retry.
                    body = delay_notice_body(receiver, entry["text"], succeeded)
                    notice = Message(address, "send.py", "Delivery retry", body, notice_key, once_per_key=True)
                    enqueue(notice, "The notice needs another attempt.", now(), recipient=StableRecipient(address),
                            membership=membership, kept_after_busy=True)
                    _ = review_hold.request_kept_delivery(staff.StaffId(address.removeprefix(STAFF_PREFIX)))
            except (OSError, ValueError, RecipientResolutionFailed, staff.StaffRefused) as error:
                if "initial_receipt" not in entry:
                    raise
                reason = f"The sender could not receive the delay notice for {receiver}. {error}"
                _ = keep_for_reader(address, "send.py", entry["text"], reason, notice_key, membership,
                                    context=entry.get("result_context", OrdinaryMessage.ORDINARY))
                record_once(notice_key)
        except (OSError, ValueError, RecipientResolutionFailed, staff.StaffRefused):
            due.append(at + review_hold.batch_retry_seconds())
    return min(due, default=None)


def _forget_kept_receipts_locked(receipts: list[str]) -> None:
    """Remove the once keys of kept messages that left the queue, so the key file does not grow."""
    if not receipts:
        return
    states = read_key_states()
    if any([states.pop(receipt, None) is not None for receipt in receipts]):
        write_key_states(states)


def kept_copy(entry: QueuedMessage, receipt: str) -> Message:
    """Rebuild the previous relay copy of a kept row."""
    try:
        stamp = read_sender_stamp(entry.get("sender_native_id", "unavailable"))
    except ValueError:
        stamp = UnavailableSender()
    return Message(_saved_mailbox_key(entry), entry["from"], entry["summary"], entry["text"], receipt,
                   entry.get("shown_sender", entry["from"]), stamp=stamp,
                   result_context=entry.get("result_context", OrdinaryMessage.ORDINARY))


def kept_copy_arrived(entry: QueuedMessage, receipt: str) -> bool:
    """Look for late proof of the previous copy. Keep its claim if there is no proof."""
    owner = _saved_mailbox_key(entry)
    timeout = shared_deadline(time.monotonic() + delivery_timeout(), 3) - time.monotonic()
    return bool(receipt) and recover_relay_body(kept_copy(entry, receipt), StableRecipient(owner), (owner,), timeout)


def close_received_unit_result(transport: QueuedMessage) -> bool:
    """End the source row if its unit received the result before the copy went to the director."""
    source_id = (transport["key"] or "").removeprefix(RESULT_HANDOFF).partition(":")[0]
    for path in (STATE / "queue").glob("staff_*.jsonl"):
        source = next((item for item in read_queue(path) if item["reason"] == RUN_RESULT and item.get("kept_id") == source_id), None)
        if source is None:
            continue
        unit = staff.authority_snapshot().by_id(staff.StaffId(source["to"].removeprefix(STAFF_PREFIX)))
        receipt = source.get("kept_receipt", "")
        if not unit_result(source, unit) or not kept_copy_arrived(source, receipt):
            return False
        with locked():
            close_unit_result_locked(source)
            _rewrite_queue(path, [row for row in result_rows_locked(path)
                                  if not isinstance(row, ReadableQueueRow) or row.message.get("kept_id") != source_id])
            _forget_kept_receipts_locked([receipt, kept_attempt_key(source)])
            log_kept_locked(source, "delivered", "recovered receipt")
        return True
    return False


def send_kept(entry: QueuedMessage, receipt: str) -> Result:
    """Keep the original key in the queue. A failed relay blocks further sends with that key."""
    key = entry["key"]
    if (result_transport(entry) or queued_once(entry) or entry["reason"] == REPEAT_KEPT
            or key and key.startswith("worker-completion:") and entry["reason"] == RELAY_FAILED):
        key = None
    arguments = ["--to", _saved_mailbox_key(entry), "--from", entry["from"], "--summary", entry["summary"],
                 "--text", entry["text"], "--key", key or receipt]
    if entry.get("arrival_warning"):
        arguments.append("--arrival-warning")
    if key is None:
        arguments.append("--once-per-key")
    else:
        arguments.extend(("--recipient-key", _saved_mailbox_key(entry)))
    options = parse(arguments)
    options = options._replace(timeout=operation_deadline.remaining(options.timeout))
    previous = kept_copy(entry, receipt)
    if key is None and not result_transport(entry):
        owner = _saved_mailbox_key(entry)
        recovered = recover_relay_body(previous, StableRecipient(owner), (owner,), options.timeout,
                                       retry_kept=True, batch_key=entry["key"])
        if recovered:
            return ConfirmedKeptDelivery("skipped", ONCE_ACCEPTED)
    if entry.get("urgent"):
        # The command line refuses --urgent with --once-per-key for a pause continuation; this is an ordinary send.
        options = options._replace(urgent=True)
    if "peer_host" in entry:
        options = options._replace(scope=NamedMachine(entry["peer_host"]), selection=RosterLookup(entry["to"]))
    result = send(options._replace(sender_origin=ForwardedSender(previous.stamp),
                                   shown_sender=ShownSender(entry.get("shown_sender", entry["from"])),
                                   kept_batch_text=entry.get("review_batch", False),
                                   kept_entry=entry, result_context=entry.get("result_context", OrdinaryMessage.ORDINARY),
                                   delivery_id=receipt, prior_copies=entry.get("prior_copies", 0)))
    if isinstance(result, CheckedRelayRejection) and not result.detail.startswith(BEFORE_ACCEPTANCE):
        return result._replace(detail=BEFORE_ACCEPTANCE + result.detail)
    return result


def urgent_joins_group(key: review_hold.BatchRecipientKey) -> bool:
    """An urgent message joins the saved group only when the group can go now. Otherwise it goes alone at once."""
    reservation = review_hold.reserved_batch(key)
    if (isinstance(reservation, review_hold.ReservedMessageBatch)
            and isinstance(once_relay_status(reservation.receipt), BatchSubmissionUnconfirmed)):
        _ = release_producer_batch(key)
        reservation = review_hold.reserved_batch(key)
    return not isinstance(reservation, review_hold.ReservedMessageBatch) or batch_can_merge_urgent(reservation)


def release_saved_batch(key: review_hold.BatchRecipientKey, selection: RecipientSelection,
                        hold: review_hold.DirectorPauseHold | review_hold.NoDirectorPause, *,
                        urgent_id: str = "", legacy: bool = False, timer_unit: str = "") -> Result:
    at = now().timestamp()
    with review_hold.read_and_format_review(key.state_path):
        if timer_unit:
            _ = review_hold.producer_timer_fired(key, timer_unit)
        review_hold.record_resumed_producer_batches(key, at, STATE, schedule=not legacy)
        _ = review_hold.recover_batch_pause_transfer(key, hold, at, STATE)
        remaining = len(review_hold.reservation_snapshot(key).reservations)
    result = NO_MESSAGE_BATCH_DUE
    attempted: set[str] = set()
    # Delivery time for an earlier batch must not reduce the next scan interval.
    scan_seconds = min(review_hold.batch_retry_seconds(), operation_deadline.remaining() / 2) / max(1, remaining)
    while True:
        operation_deadline.check()
        with review_hold.read_and_format_review(key.state_path):
            batch = review_hold.reserve_producer_batch(key, at, urgent_id=urgent_id, force=legacy,
                                                       schedule=not legacy, attempted=attempted)
            if isinstance(batch, review_hold.NoReservedMessageBatch):
                return result
            if not legacy and review_hold.has_pending_urgent(key) and batch_can_merge_urgent(batch):
                batch = review_hold.merge_pending_urgent(key, batch)
        # Try each receipt once in file order. A blocked receipt keeps its timer.
        attempted.add(batch.receipt)
        deadline = shared_deadline(math.inf, remaining)
        result = release_reserved_batch(key, selection, hold, batch, at, legacy=legacy,
                                        deadline=deadline, receipt_deadline=time.monotonic() + scan_seconds)
        remaining -= 1
        if isinstance(result, DirectorBatchLockBusy) or (urgent_id and any(item.message_id == urgent_id for item in batch.messages)):
            return result
        at = now().timestamp()


def report_archived_producer_batch(key: review_hold.BatchRecipientKey, batch: review_hold.ReservedMessageBatch,
                                   body: str) -> None:
    path = review_hold.uncertain_batch_log(key.state_path)
    detail = f"Delivery to {key.value} remains unconfirmed. The timer stopped for group {batch.id}. Recover it from {path}."
    if not batch.archived:
        log(Message(key.value, "send.py", "Producer group", body, batch.receipt), Result("kept", detail), now())
    membership = staff.authority_snapshot()
    recipients: dict[str, list[str]] = {}
    for message in batch.messages:
        if isinstance(message, review_hold.DirectorReviewMessage):
            address = staff_queue_key(message.sender_staff_id)
        else:
            try:
                if isinstance(read_sender_stamp(message.native_id), UnavailableSender):
                    continue
            except ValueError:
                continue
            address = message.native_id
        recipients.setdefault(address, []).append(_message_summary(message.text))
    if not recipients:
        try:
            holder = message_notice_holder(membership)
        except staff.StaffRefused:
            _ = keep_for_reader(key.value, "send.py", detail, "No sender address.", batch.receipt, membership,
                                context=OrdinaryMessage.ORDINARY)
            return
        recipients[staff_queue_key(holder.id)] = [_message_summary(item.text) for item in batch.messages]
    states: KeyStates = read_key_states(require_readable=True) if batch.archived else {}
    for address in sorted(recipients):
        notice_key = f"missing-recipient:archive:{batch.receipt}:{address}"
        if notice_key in states and address in states[notice_key]["last"]:
            continue
        text = "\n".join((detail, *recipients[address]))
        notice = Message(address, "send.py", "Saved producer group", text, notice_key, once_per_key=True)
        enqueue(notice, "delivery notice", now(), recipient=StableRecipient(address),
                membership=membership, kept_after_busy=True)
        _ = review_hold.request_kept_delivery(staff.StaffId(address.removeprefix(STAFF_PREFIX)))


def release_reserved_batch(key: review_hold.BatchRecipientKey, selection: RecipientSelection,
                           hold: review_hold.DirectorPauseHold | review_hold.NoDirectorPause,
                           batch: review_hold.ReservedMessageBatch, at: float, *, legacy: bool,
                           deadline: float, receipt_deadline: float) -> Result:
    with review_hold.read_and_format_review(key.state_path):
        summary = "Saved review messages" if legacy else "Messages for the producer"
        body = (summary if batch.archived or isinstance(hold, review_hold.DirectorPauseHold)
                else review_hold.file_release(key, batch, at))
    settlement = review_hold.BatchSettlement.RETRY
    exhausted = batch.archived
    try:
        if batch.archived:
            return Result("kept", f"Group {batch.id} is in {review_hold.uncertain_batch_log(key.state_path)}.")
        timeout = min(operation_deadline.remaining(delivery_timeout()), max(0.0, deadline - time.monotonic()))
        options = Options(selection, "send.py", summary, batch.receipt, None, LocalOnly(), timeout,
                          "note", NoUserRecipient(), body, None, once_per_key=True, review_delivery=True,
                          sender_origin=BatchSender(),
                          receipt_deadline=receipt_deadline,
                          producer_release=LegacyReviewDelivery(batch, key) if legacy else batch)
        try:
            with operation_deadline.within(deadline):
                operation_deadline.check()
                result = send(options)
        except review_hold.DirectorReleaseLockBusy:
            raise
        except TimeoutError:
            result = ProducerRelayPending("pending", BATCH_SUBMISSION_UNCONFIRMED)
        confirmed = result.outcome in ("sent", "kept", "queued") or (
            result.outcome == "skipped" and is_once_accepted_skip(result.detail))
        with review_hold.read_and_format_review(key.state_path):
            waits_for_resume = confirmed and review_hold.producer_batch_waits_for_resume(key, batch)
        if confirmed and (warning := result.arrival_warning):
            limit = conf.read("send").number("session_batch_minutes") * 60
            expired = batch.scan_started is not None and at >= batch.scan_started + limit
            if not save_arrival_warnings(batch_sources(batch.messages), key.value, warning, batch.receipt, expired=expired):
                settlement = review_hold.BatchSettlement.INCOMPLETE
                return Result("pending", "Codex accepted the group. Its sender notices still need storage.", arrival=result.arrival)
        if confirmed and result.arrival is not codex_daemon.ClientPresence.UNCHECKED:
            with key_states(require_readable=True) as states:
                if batch.receipt in states:
                    _ = states[batch.receipt].pop("arrival", None)
        if confirmed and not waits_for_resume:
            identity = staff.StaffId(review_hold.review_batch_recipient(key))
            record_released_acceptances(batch.messages, staff_queue_key(identity), now().timestamp())
        if confirmed:
            settlement = review_hold.BatchSettlement.ACCEPTED
        elif isinstance(result, ProducerCopiesExhausted):
            exhausted = True
        elif isinstance(result, ProducerRelayStalled):
            exhausted = batch.stalls + 1 >= delivery_copy_limit()
            settlement = review_hold.BatchSettlement.STALLED
        elif isinstance(result, (ProducerReceiptIncomplete, CodexBatchPending)):
            limit = conf.read("send").value("receipt_scan_max_seconds", conf.positive_whole, default=300)
            exhausted = batch.scan_started is not None and now().timestamp() >= batch.scan_started + limit
            settlement = review_hold.BatchSettlement.INCOMPLETE
        elif isinstance(result, ProducerRelayPending):
            settlement = review_hold.BatchSettlement.RETRY
        elif result.outcome in ("failed", "refused") and not isinstance(result, UncertainRelayDelivery):
            settlement = review_hold.BatchSettlement.REFUSED
        elif isinstance(result, UncertainRelayDelivery) and (batch.stalls or batch.scan_started is not None):
            settlement = review_hold.BatchSettlement.PROGRESS
        elif isinstance(result, UncertainBatchDelivery) or (
                result.outcome == "pending" and not isinstance(result, CodexBatchPending)
                and batch_submission_started(batch.receipt)):
            settlement = review_hold.BatchSettlement.UNCERTAIN
    finally:
        with review_hold.read_and_format_review(key.state_path):
            if exhausted:
                settlement = review_hold.BatchSettlement.UNCERTAIN
            review_hold.settle_producer_batch(
                key, batch, now().timestamp(), settlement, schedule=not legacy,
                after_archive=(lambda: report_archived_producer_batch(key, batch, body)) if exhausted else None)
    if (not confirmed and not exhausted and settlement is not review_hold.BatchSettlement.UNCERTAIN
            and not isinstance(result, DirectorBatchLockBusy)):
        log_busy_reservations(key, result.detail, only=batch.receipt)
    return result


def repeat_guard_protected(message: Message) -> bool:
    return (message.human or message.sender.casefold() == USER
            or message.message_kind is review_hold.SessionMessageKind.USER_ANNOUNCEMENT)


def director_message_is_urgent(message: Message, options: Options) -> bool:
    return options.urgent or message.text.upper().startswith(("URGENT:", "FAULT:", "OUTAGE:", "BLOCKED:"))


def batch_message(message: Message, recipient: StableRecipient, started: datetime, membership: staff.StaffSnapshot,
                  *, urgent: bool) -> review_hold.ReviewMessage:
    stamp = message.stamp
    arrival_warning = message.message_kind is review_hold.SessionMessageKind.ARRIVAL_WARNING
    fields = (message.shown_sender, started.timestamp(), delivery_preview(message.text, urgent=urgent),
              sender_native_id(stamp), message.key or "", recipient.value if message.key is not None else "",
              message.once_per_key)
    if isinstance(stamp, (ClaudeSender, CodexSender)):
        identity = stamp.session_id if isinstance(stamp, ClaudeSender) else stamp.thread_id
        source = membership.by_current_session(identity)
        if source is not None:
            return review_hold.DirectorReviewMessage(*fields, sender_staff_id=source.id, arrival_warning=arrival_warning)
    return review_hold.ReviewMessage(*fields, arrival_warning=arrival_warning)


def director_batch_message(message: Message, options: Options, membership: staff.StaffSnapshot,
                           started: datetime) -> review_hold.DirectorReviewMessage | review_hold.NoBatchWait:
    if (isinstance(options.sender_origin, ForwardedSender)
            or message.key is not None or options.review_delivery or repeat_guard_protected(message)
            or isinstance(options.selection, WorkerHolderRecipient) or director_message_is_urgent(message, options)):
        return review_hold.NoBatchWait.DIRECT
    stamp = message.stamp
    if isinstance(stamp, UnavailableSender):
        return review_hold.NoBatchWait.DIRECT
    identity = stamp.session_id if isinstance(stamp, ClaudeSender) else stamp.thread_id
    source = membership.by_current_session(identity)
    if (source is None or base_kind(source.kind) not in ("showrunner", "unit", "producer")
            or options.sender is not None and options.sender.casefold() != source.name.casefold()):
        return review_hold.NoBatchWait.DIRECT
    saved = review_hold.DirectorReviewMessage(message.shown_sender, started.timestamp(),
        delivery_preview(message.text, urgent=False), sender_native_id(stamp), sender_staff_id=source.id,
        arrival_warning=message.message_kind is review_hold.SessionMessageKind.ARRIVAL_WARNING)
    if review_hold.director_batch_notice_bytes((saved,)) > review_hold.director_batch_bytes():
        return review_hold.NoBatchWait.DIRECT
    return saved


def confirmed_director_socket(plan: RelayPlan, timeout: float) -> bool:
    if not isinstance(plan, RelayAttempt):
        return False
    attempt = plan.message.claude_attempt
    if not isinstance(attempt, ClaudeDeliveryAttempt):
        return False
    if isinstance(_validate_attempt_recipient(attempt), unit_lookup.SocketUnavailable):
        return False
    peer = unit_lookup.connect_claude_socket(attempt.socket, attempt.pid, attempt.started, timeout=min(timeout, 1.0))
    if isinstance(peer, unit_lookup.SocketUnavailable):
        return False
    peer.close()
    return True


@dataclass(frozen=True)
class DirectorBatchFallback:
    repeat: repeat_guard.Decision
    receipt: str


def kept_for_batch(name: str, release: review_hold.ProducerReleaseTime | review_hold.NoReservedMessageBatch) -> BatchHandoff:
    reason = f"saved for the batch to {name}"
    if isinstance(release, review_hold.ProducerReleaseTime):
        with suppress(OSError, ValueError):
            at = datetime.fromtimestamp(math.ceil(release.epoch / 60) * 60, user_zone())
            offset = at.strftime("%z")
            zone = offset[:3] if offset[3:] == "00" else f"{offset[:3]}:{offset[3:]}"
            return BatchHandoff("kept", f"{reason}; release by {at:%H:%M} {zone}")
    return BatchHandoff("kept", reason + "; release time unavailable")


@dataclass
class UrgentWait:
    deadline: float
    defer: bool = False
    before_delivery: bool = False
    not_arrived: str = ""

    def check_key(self, check: Callable[[], Result | None]) -> Result | None:
        if not self.defer:
            try:
                with review_hold.limit_message_wait(self.deadline):
                    return check()
            except review_hold.DirectorReleaseLockBusy:
                self.defer = True
        # Check the atomic snapshot before storage. The release checks the claim under the lock.
        return None


class UrgentStateBusy(Exception):
    """The urgent send needs shared state before it can save or deliver the message."""


@contextmanager
def urgent_state_check() -> Generator[None]:
    """Retry only checks that precede acceptance."""
    try:
        with review_hold.producer_release():
            yield
    except review_hold.DirectorReleaseLockBusy as error:
        raise UrgentStateBusy(str(error)) from error


def keep_producer_send(message: Message, row: staff.StaffRow, stable: StableRecipient,
                       attempt: StableRecipient, started: datetime, window: timedelta | None, *,
                       urgent: bool, wait: review_hold.BatchWait = review_hold.BatchWait.GROUP,
                       saved: review_hold.ReviewMessage, conversation: ExitStack | None = None,
                       ) -> Result | repeat_guard.Decision | DirectorBatchFallback | None:
    is_director = wait is review_hold.BatchWait.DIRECTOR
    batch_key = (review_hold.BatchRecipientKey.director(str(row.current_session)) if is_director
                 else review_hold.BatchRecipientKey(str(row.id)))
    held: repeat_guard.Decision | None = None
    reservation_attempt = repeat_guard.Attempt(message.sender, attempt.value, message.text, machine(),
                                               started.timestamp(), repeat_guard_protected(message))
    stored = False
    try:
        if is_director:
            _ = release_director_batch(str(row.current_session), wait_for_message_state=False)
        elif not urgent:
            _ = release_producer_batch(batch_key)
        with urgent_state_check() if urgent else nullcontext():
            prior = recorded_delivery(replace(message, to=stable.value), window, started,
                                      aliases=(attempt.value, staff_queue_key(row.id)))
        if isinstance(prior, RepeatAccepted):
            return prior.skipped(review_delivery=message.review_delivery)
        if isinstance(prior, RepeatPending):
            return Result("pending", prior.reason)
        if is_director and not review_hold.director_batch_fits(batch_key, saved):
            _ = release_director_batch(str(row.current_session), force=True, wait_for_message_state=False)
            if not review_hold.director_batch_fits(batch_key, saved):
                return None
        if ((message.key or "").startswith(RESULT_HANDOFF) and isinstance(message.result_context, dict)
                and message.result_context["role"] == "handoff"):
            held = repeat_guard.Decision()
        else:
            held = repeat_guard.check(STATE / "repeats", reservation_attempt)
        if held.held:
            if message.review_delivery:
                record_acceptance(replace(message, to=stable.value), started, wait=HandoffWait.HELD)
            return RepeatGuardHeld("held", f"{REPEAT_GUARD_DETAIL}copy {held.copies} held; owner notice queued")
        # Only the caller that can release now may check a reserved receipt under the shared lock.
        reservation = (review_hold.reserved_batch(batch_key) if urgent and conversation is not None and message.key
                       else review_hold.NoReservedMessageBatch.EMPTY)
        if (isinstance(reservation, review_hold.ReservedMessageBatch)
                and isinstance(once_relay_status(reservation.receipt), BatchSubmissionUnconfirmed)):
            _ = release_producer_batch(batch_key)
            reservation = review_hold.reserved_batch(batch_key)
        replace_reserved_key = (isinstance(reservation, review_hold.ReservedMessageBatch)
                                and batch_can_merge_urgent(reservation))
        generation: review_hold.DirectorBatchGeneration | review_hold.NoDirectorBatchGeneration
        attempt_process = message.claude_attempt
        if is_director and isinstance(attempt_process, ClaudeDeliveryAttempt):
            generation = review_hold.DirectorBatchGeneration(attempt_process.pid, attempt_process.started)
        else:
            generation = review_hold.NoDirectorBatchGeneration.UNPROVED
        message.acceptance.start()
        try:
            kept = review_hold.keep_producer_message(batch_key, saved, urgent=urgent,
                                                     replace_reserved_key=replace_reserved_key, wait=wait,
                                                     generation=generation,
                                                     director_owner=row.id if is_director else review_hold.NoDirectorBatchOwner.UNSAVED)
        except review_hold.DirectorTimerUnavailable:
            return held
        except conf.Unusable as error:
            # Batch configuration is read before the timer or message is saved.
            if is_director:
                return held
            if held.copies:
                repeat_guard.cancel(STATE / "repeats", reservation_attempt)
            return RecipientNotReached("failed", f"producer batch for {row.name}: {error}")
        except (OSError, ValueError) as failure:
            if is_director:
                try:
                    if review_hold.producer_message_is_saved(batch_key, saved):
                        _save_transport_proof(message.acceptance, "accepted")
                        release: review_hold.ProducerReleaseTime | review_hold.NoReservedMessageBatch = (
                            review_hold.NoReservedMessageBatch.EMPTY)
                        with suppress(OSError, ValueError):
                            release = review_hold.producer_batch_release_time(batch_key)
                        return kept_for_batch(row.name, release)
                except (OSError, ValueError) as error:
                    print(f"director group for {row.current_session}: {one_line(str(error))}", file=sys.stderr)
                    return DirectorBatchFallback(held, director_fallback_receipt(saved))
            elif isinstance(failure, AtomicPublicationFailed):
                _save_transport_proof(message.acceptance, "rejected")
            raise
        if isinstance(kept, review_hold.AlreadyKeptForReview):
            if held.copies:
                repeat_guard.cancel(STATE / "repeats", reservation_attempt)
            _save_transport_proof(message.acceptance, "accepted")
            return BatchHandoff("skipped", ONCE_ACCEPTED if message.once_per_key
                                or isinstance(message.acceptance, StaffTransportAcceptance)
                                else f"key {message.key!r} is already held for {row.name}")
        stored = True
        _save_transport_proof(message.acceptance, "accepted")
        if urgent and conversation is not None:
            # The saved group can now survive a timeout. Release only the conversation lock.
            conversation.close()
            result = release_producer_batch(batch_key, urgent_id=saved.message_id)
            confirmed = result.outcome == "sent" or (
                result.outcome == "skipped" and is_once_accepted_skip(result.detail))
            if confirmed and review_hold.producer_message_is_saved(batch_key, saved):
                result = release_producer_batch(batch_key, urgent_id=saved.message_id)
            if result.outcome in ("sent", "kept") and not review_hold.producer_message_is_saved(batch_key, saved):
                return result
        handoff = kept_for_batch(row.name, kept)
        if not is_director and not urgent:
            return BatchHandoff("kept", handoff.detail + " unless nate types again")
        return handoff
    except review_hold.DirectorReleaseLockBusy as error:
        if not stored and held and held.copies and not held.held:
            repeat_guard.cancel(STATE / "repeats", reservation_attempt)
        if urgent:
            raise UrgentStateBusy(str(error)) from error
        raise
    except (OSError, ValueError, staff.StaffRefused) as error:
        if is_director:
            print(f"director group for {row.current_session}: {one_line(str(error))}", file=sys.stderr)
            return held
        if stored:
            return BatchHandoff("kept", f"Saved for {row.name}. Release error: {error}")
        if held and held.copies and not held.held:
            repeat_guard.cancel(STATE / "repeats", reservation_attempt)
        return Result("failed", f"producer batch for {row.name}: {error}")


def release_legacy_before_send(route: DeliveryRoute, recipient: ClaudeRecipientIdentity | NoRelayReplyMailbox,
                               membership: staff.StaffSnapshot) -> None:
    if (isinstance(route, (RemoteDelivery, UserDelivery, RecipientAbsent, RecipientClosed))
            or isinstance(recipient, RelayProcessRecipient)):
        return
    conversation = (route.thread_id if isinstance(route, (CodexPaneRecipient, CodexSessionRecipient))
                    else str(route.row.current_session) if isinstance(route, PaneWorkerRecipient)
                    else conversation_recipient(recipient).conversation
                    if not isinstance(recipient, NoRelayReplyMailbox) else "")
    if conversation:
        try:
            _ = release_legacy_review(conversation, membership)
        except (*review_hold.BATCH_READ_ERRORS, staff.StaffRefused) as error:
            print(f"saved review messages: {error}", file=sys.stderr)


def _send_with_review(options: Options, membership: staff.StaffSnapshot,
                      delivery_access: ExitStack, notices: ExitStack, *,
                      owner: staff.StaffOwner | UnqualifiedStaffLookup = UnqualifiedStaffLookup.LEGACY) -> Result:
    if options.to == USER and not options.text_id:
        return Result("refused", push_texts.TEMPLATE_REQUIRED)
    if options.to == USER:
        from scripts.notify import review
        options = options._replace(timeout=max(options.timeout, review.user_send_seconds()))
    text = body_text(options).rstrip("\n")
    if not text.strip() and not options.text_id:
        usage_error("the message is empty")
    urgent = options.urgent or text.startswith(review_hold.URGENT_PREFIX)
    wait = UrgentWait(time.monotonic() + min(1.0, options.timeout) if urgent else math.inf)
    while True:
        with ExitStack() as attempt:
            wait.before_delivery = False
            try:
                result = _send_review_text(options, text, membership, attempt, notices, owner, wait)
            except UrgentStateBusy:
                pass
            except review_hold.DirectorReleaseLockBusy:
                if not wait.before_delivery:
                    raise
            else:
                _ = delivery_access.enter_context(attempt.pop_all())
                if options.review_delivery and isinstance(options.recipient_identity, LogicalRecipientIdentity):
                    result = review_wait_reason(result, options.key or "", options.recipient_identity.name)
                return result._replace(not_arrived=wait.not_arrived) if wait.not_arrived else result
        # Close the conversation before waiting. Recheck the recipient and key on retry.
        if not wait.defer and time.monotonic() >= wait.deadline:
            wait.defer = True
            continue
        try:
            timeout = None if wait.defer else max(0.0, wait.deadline - time.monotonic())
            with review_hold.lock_message_state(STATE, timeout=timeout):
                pass
        except TimeoutError:
            wait.defer = True


def _message_summary(text: str) -> str:
    first = next(iter(text.strip().splitlines()), "")
    if len(first) <= 60:
        return first
    boundary = re.match(r".{1,59}(?=\s)", first)
    return (boundary[0].rstrip() if boundary else first[:59]) + "…"


def _message_roster(options: Options, target: str, membership: staff.StaffSnapshot, registry: sessions.RegistryRead,
                    records: list[sessions.SessionRecord], stamp: SenderStamp, *, native: bool, fixed: bool,
                    needs_recipient_roster: bool, needs_sender_roster: bool) -> tuple[roster.Roster, bool]:
    from scripts.message import roster

    local_recipient = ""
    if needs_recipient_roster:
        if native:
            local = sessions.addressed(target, records)
            if local is not None:
                local_recipient = local["sessionId"]
        elif not fixed and target.startswith("codex:"):
            local_member = _staff_recipient_match(target, membership)
            if isinstance(local_member, staff.StaffRow) and _local_worker(local_member, membership):
                local_recipient = str(local_member.current_session)
        elif not target.startswith(("session:", "worker:", "codex:")):
            local_member = resolve_staff_recipient(target, membership, records=records)
            if (isinstance(local_member, staff.StaffRow) and base_kind(local_member.kind) != "worker"
                    and sessions.addressed(f"session:{local_member.current_session}", records) is not None):
                local_recipient = str(local_member.current_session)
    participants: roster.AllRosterSessions | roster.MessageParticipants = roster.AllRosterSessions()
    if local_recipient and not options.skip_closed:
        identities = {local_recipient}
        if isinstance(stamp, ClaudeSender):
            identities.add(stamp.session_id)
        elif isinstance(stamp, CodexSender):
            identities.add(stamp.thread_id)
        participants = roster.MessageParticipants(frozenset(identities))
    roster_worker = (target.startswith(WORKER_PREFIX) and _roster_announcement(options)
                     and membership.completeness is staff.StaffCompleteness.INCOMPLETE)
    roster_membership = membership
    if roster_worker:
        # Use retained rows to find live workers. Route each send with the roster evidence.
        try:
            roster_membership = staff.local_snapshot()
        except staff.StaffUnreadable:
            pass
    observed = (roster.roster(os.environ, roster.ThisMachine(), membership=roster_membership, registry=registry,
                             participants=participants) if needs_recipient_roster or needs_sender_roster
                else roster.Roster([], []))
    return observed, roster_worker


@dataclass(frozen=True)
class ReviewRoute:
    membership: staff.StaffSnapshot
    registry: sessions.RegistryRead
    running: list[sessions.SessionRecord]
    records: list[sessions.SessionRecord]
    observed: roster.Roster
    member: staff.StaffRow | NoStaffRecipient
    route: DeliveryRoute
    mailbox: ClaudeMailbox | NoRelayReplyMailbox
    destination: str
    stamp: SenderStamp
    relay_stamp: SenderStamp | None
    fixed: bool
    raw_socket: bool


def _review_route(options: Options, membership: staff.StaffSnapshot,
                  owner: staff.StaffOwner | UnqualifiedStaffLookup) -> ReviewRoute | Result:
    from scripts.message import roster

    forwarded_conversation = isinstance(options.selection, ForwardedConversation)
    target = (staff_queue_key(options.selection.staff_id)
              if isinstance(options.selection, WorkerHolderRecipient) else options.to)
    needs_recipient_roster = (target != USER and not forwarded_conversation
                              and not target.startswith("uds:") and not isinstance(options.scope, NamedMachine))
    if isinstance(owner, staff.StaffOwner) and owner.family == "codex" and staff.worktree_host(owner.host) == staff.worktree_host(machine()):
        needs_recipient_roster = True
    needs_sender_roster = options.to != USER and isinstance(options.shown_sender, SenderNotResolved)
    reads_registry = (needs_recipient_roster or needs_sender_roster
                      or (options.to != USER))
    registry = sessions.read_registry() if reads_registry else sessions.RegistryRead((), ())
    running = sessions.running_records(registry)
    if reads_registry:
        membership = replace(membership, running_sessions=frozenset(record["sessionId"] for record in running))
    records = [record for record in running if sessions.messaging_socket_exists(record)]
    origin = options.sender_origin
    source_stamp = origin_stamp(origin)
    batch_sender = isinstance(origin, BatchSender)
    stamp = UnavailableSender() if batch_sender else source_stamp
    fixed = isinstance(options.selection, FixedStaffLookup)
    native = isinstance(owner, UnqualifiedStaffLookup) and not fixed and target.startswith("session:")
    # Only a miss can skip routing. A possible match needs a fresh transport lookup.
    cycle = _absence_cycle.get()
    if (options.kept_entry is not None and cycle is not None
            and isinstance(options.scope, LocalThenPeer) and isinstance(owner, UnqualifiedStaffLookup)
            and not fixed and target.startswith((SESSION_PREFIX, CODEX_PREFIX))
            and not is_delivery_notice(options.kept_entry["key"] or "")):
        session = target.partition(":")[2]
        current = membership.session_member(session) if native else (
            membership.by_current_session(session) or membership.by_id(staff.StaffId(session)))
        if (session and current is None and membership.completeness is staff.StaffCompleteness.COMPLETE
                and isinstance(sessions.session_liveness(session, registry), sessions.SessionNotLive)):
            evidence = cycle.evidence(membership)
            if not any(_native_address_matches(target, rows.entries) for rows in (evidence.local, evidence.peer)):
                return KeptLookupMiss("retry", "no confirmed session route")
    if (needs_recipient_roster and isinstance(owner, UnqualifiedStaffLookup) and not fixed and _new_name(target, membership)
            and isinstance(resolve_staff_recipient(target, membership, records=records), NoStaffRecipient)
            and all(record["name"].casefold() != target.casefold() for record in running)):
        # The refusal of a former name needs only the staff rows and the names of the live sessions here.
        needs_recipient_roster = needs_sender_roster = False
    observed, roster_worker = _message_roster(options, target, membership, registry, records, stamp,
                                              native=native, fixed=fixed, needs_recipient_roster=needs_recipient_roster,
                                              needs_sender_roster=needs_sender_roster)
    if options.kept_entry is not None and target.startswith((SESSION_PREFIX, CODEX_PREFIX, STAFF_PREFIX)):
        identity = target.partition(":")[2]
        worker = (membership.by_id(staff.StaffId(identity)) if target.startswith(STAFF_PREFIX)
                  else membership.session_member(identity) if target.startswith(SESSION_PREFIX)
                  else membership.by_current_session(identity))
        if worker is not None and base_kind(worker.kind) == "worker":
            for row in observed.entries:
                if roster.is_closed_or_stopped_worker(row) and (
                        isinstance(row.session, roster.ClaudeSession) and row.session.session_id == worker.current_session
                        or isinstance(row.thread, roster.CodexThread) and row.thread.thread_id == worker.current_session):
                    return KeptRecipientOffline("retry", row.status)
    raw_socket = not fixed and target.startswith("uds:")
    if isinstance(owner, staff.StaffOwner):
        member = owner.row
    elif isinstance(options.selection, FixedStaffLookup):
        member = options.selection.member(membership)
    elif raw_socket or native and not forwarded_conversation:
        member = NoStaffRecipient()
    else:
        member = resolve_staff_recipient(target, membership, observed=observed.entries)
    if isinstance(member, RecipientLookupFailed):
        print(f"send.py: {member.reason}", file=sys.stderr)
        if isinstance(member, AmbiguousStaffName):
            raise RecipientNameAmbiguous(member.reason)
        raise RecipientResolutionFailed(member.reason)
    mailbox: ClaudeMailbox | NoRelayReplyMailbox = NO_RELAY_REPLY_MAILBOX
    if native:
        host = options.scope.host if isinstance(options.scope, NamedMachine) else machine()
        mailbox = ConversationRecipient(host, options.to[8:])
    elif raw_socket:
        owners = {row["sessionId"] for row in running if row["messagingSocketPath"] == options.to[4:]}
        if len(owners) == 1:
            mailbox = ConversationRecipient(machine(), owners.pop())
    elif isinstance(member, staff.StaffRow):
        mailbox = StaffClaudeRecipient(member.id, ConversationRecipient(machine(), str(member.current_session)))

    route: DeliveryRoute
    if isinstance(owner, staff.StaffOwner):
        route = _resolve_owner_route(owner, options.scope, observed)
    elif options.to == USER:
        route = (RemoteDelivery(options.scope.host, USER) if isinstance(options.scope, NamedMachine)
                 else UserDelivery())
    elif forwarded_conversation:
        route = ClaudeRecipient(options.to)
    else:
        try:
            selected = options.selection if isinstance(options.selection, FixedStaffLookup) else target
            route = resolve_recipient(selected, options.scope, observed, membership=membership, records=running,
                                      skip_closed=options.skip_closed, roster_worker=roster_worker)
        except RecipientNameMissing as error:
            from scripts.message import failed_lookup

            if options.kept_entry is not None:
                return KeptLookupMiss("retry", error.reason)
            if options.report_recipient:
                print("SEND_RECIPIENT_MISSING", file=sys.stderr)
            if options.retains_body:
                log_unrouted_kept(options, error.reason)
            elif options.failure_log is None and not options.no_accounting:
                failed_lookup.report(options.sender or default_sender(), options.to, f"send.py: {error.reason}")
            raise
        except SystemExit as error:
            if error.code != 2 or isinstance(error, RecipientResolutionFailed):
                raise
            raise RecipientResolutionFailed("the recipient could not be resolved") from error
    if options.kept_entry is not None and isinstance(options.scope, LocalThenPeer):
        if isinstance(member, staff.StaffRow) and isinstance(route, (QueuedStaffRecipient, RecipientLookupFailed)):
            host = staff.member_machine(member)
            if host and not _on_this_machine(member, membership):
                peer = machine_routes.machine_alias(host)
                if isinstance(peer, machine_routes.MachineAlias):
                    route = RemoteDelivery(peer.alias, target)
                else:
                    return Result("retry", "the recipient machine is unknown")
        if isinstance(route, (QueuedStaffRecipient, RecipientLookupFailed)) and observed.problems:
            return KeptLookupMiss("retry", "the roster is incomplete")
    if (options.once_per_key and options.key is not None and not isinstance(route, RemoteDelivery)
            and "once_remote" in read_key_states().get(options.key, {"last": {}})):
        return Result("pending", ONCE_REMOTE_UNCONFIRMED)
    destination = route.address if isinstance(route, SessionRecipient | QueuedStaffRecipient | RemoteDelivery) else options.to
    if isinstance(route, RemoteDelivery) and route.selected_conversation:
        mailbox = ConversationRecipient(route.host, route.address[8:])
    elif isinstance(route, ClaudeRecipient) and isinstance(mailbox, NoRelayReplyMailbox) and not raw_socket:
        selected = sessions.addressed(destination, running, membership=membership)
        if destination.startswith("session:"):
            mailbox = ConversationRecipient(machine(), destination[8:])
        elif selected is not None:
            mailbox = ConversationRecipient(machine(), selected["sessionId"])
    if isinstance(route, CodexSessionRecipient):
        for warning in observed.warnings:
            if isinstance(warning, roster.CodexClientWarning) and warning.startswith(route.address + ". "):
                print(f"send.py: {warning}", file=sys.stderr)
                break
    return ReviewRoute(membership, registry, running, records, observed, member, route, mailbox, destination,
                       stamp, source_stamp if batch_sender else None, fixed, raw_socket)


def _pause_error(destination: str, error: OSError | ValueError) -> Result:
    if isinstance(error, review_hold.DirectorReleaseLockBusy):
        raise error
    return Result("failed", f"pause hold for {destination}: {error}")


def _finish_urgent_delivery(urgent_producer: bool, conversation: ExitStack) -> None:
    if urgent_producer:
        conversation.close()


def ordinary_review(options: Options) -> bool:
    return options.review_delivery and not options.once_per_key and options.kept_entry is None


def worker_session(route: object) -> str:
    """Return the current session of a pane worker, or no text for another route."""
    return str(route.row.current_session or "") if isinstance(route, PaneWorkerRecipient) else ""


def count_worker_copy(options: Options, session: str, review_key: str | None, person: str) -> None:
    """Count a submitted worker copy for its review notice. A kept row names its own notice."""
    if (kept := options.kept_entry) is not None:
        review_key, person = (kept["key"], kept.get("review_recipient", "")) if "review_notice" in kept else (None, "")
    if session and review_key and person:
        record_worker_session(review_key, person, session)


def _with_unread_header(message: Message, entry: QueuedMessage | None) -> Message:
    """Give a message that the previous session did not read its original header."""
    if not entry or "unread_header" not in entry:
        return message
    header, _, original_id = entry["unread_header"].partition(" · Delivery ID: ")
    return replace(message, sent_header=header, delivery_id=original_id,
                   kept_batch_text=message.kept_batch_text or message.text.endswith(f"Batch receipt: {original_id}"))


def _send_review_text(options: Options, text: str, membership: staff.StaffSnapshot,
                      delivery_access: ExitStack, notices: ExitStack,
                      owner: staff.StaffOwner | UnqualifiedStaffLookup, urgent_wait: UrgentWait) -> Result:
    summary = options.summary or _message_summary(text)
    if options.forwarded_kept:
        # The sending machine owns the row and its copy count.
        forwarded: UnkeyedMessage = {"turn_order": 0, "to": options.to, "from": options.sender or "send.py", "text": text,
                                     "time": now().isoformat(), "key": None, "summary": summary, "reason": "peer retry"}
        options = options._replace(kept_entry=forwarded)
    resolved = _review_route(options, membership, owner)
    if isinstance(resolved, Result):
        return resolved
    membership = resolved.membership
    records = resolved.records
    observed = resolved.observed
    member = resolved.member
    route = resolved.route
    mailbox = resolved.mailbox
    destination = resolved.destination
    stamp = resolved.stamp
    fixed = resolved.fixed
    raw_socket = resolved.raw_socket
    sender = options.sender or default_sender()
    if options.to == USER and options.sender is None and sender != "send.py":
        options = options._replace(answerable=True)
    emergency = options.to == USER and options.need == "blocked"
    key = user_emergency_key(sender, summary) if emergency and options.key is None else options.key
    display = (options.shown_sender.text if isinstance(options.shown_sender, ShownSender)
               else sender_shown_name(sender, stamp, observed) if options.to != USER else sender)
    started = now()
    claude_route = isinstance(route, (ClaudeRecipient, QueuedStaffRecipient))
    claude_worker = (isinstance(route, PaneWorkerRecipient)
                     and any(record["sessionId"] == route.row.current_session for record in resolved.running))
    saved_batch = options.producer_release
    legacy_delivery = isinstance(saved_batch, LegacyReviewDelivery)
    producer_release = saved_batch.batch if isinstance(saved_batch, LegacyReviewDelivery) else saved_batch
    batch_delivery = isinstance(producer_release, review_hold.ReservedMessageBatch)
    message = Message(destination, sender, summary, text, key, display, options.human, stamp,
                      review_delivery=options.review_delivery, sent_header=sent_line(started), implicit_sender=options.sender is None,
                      review_batch=batch_delivery or options.director_release and claude_route,
                      arrival_sources=producer_release.messages if isinstance(producer_release, review_hold.ReservedMessageBatch) else (),
                      urgent=(options.urgent and (claude_route or claude_worker)
                              or isinstance(producer_release, review_hold.ReservedMessageBatch) and bool(producer_release.urgent_id)),
                      once_per_key=options.once_per_key, message_kind=options.message_kind,
                      acceptance=options.acceptance, review_ask=options.review_ask,
                      relay_sender_stamp=resolved.relay_stamp,
                      kept_batch_text=options.kept_batch_text, socket_reply=raw_socket or options.socket_reply,
                      result_context=options.result_context)
    message = _with_unread_header(message, options.kept_entry)
    if claude_route and fixed:
        assert isinstance(mailbox, StaffClaudeRecipient)
        plan = _claude_delivery_plan(message, mailbox, resolved.registry, resolved.running)
        if isinstance(plan, SessionIdWithoutLiveRecipient):
            plan = ClaudeRoutingFailed(unit_lookup.SocketUnavailable(
                f"no live Claude session answers to staff ID {mailbox.staff_id}"))
    elif claude_route:
        plan = relay_plan(message, resolved.registry, resolved.running, membership, mailbox)
        if isinstance(plan, NativeRelayReply):
            return _send(options._replace(selection=RosterLookup(plan.address), text=text, file=None, socket_reply=True), membership=membership)
    else:
        plan = ClaudeRoutingFailed(unit_lookup.SocketUnavailable("this route does not use a Claude socket"))
    if isinstance(route, QueuedStaffRecipient) and not isinstance(plan, SessionIdWithoutLiveRecipient):
        route = ClaudeRecipient(route.address)
    unproved_claude = (claude_route and isinstance(plan, ClaudeRoutingFailed)
                       or isinstance(route, RecipientLookupFailed) and raw_socket)
    if isinstance(plan, ClaudeRoutingFailed) and claude_route:
        reason = plan.failure.reason
        route = RecipientLookupFailed(reason, temporary=bool(resolved.registry.unreadable) or _transient_socket_error(reason))
    announcement = options.message_kind is review_hold.SessionMessageKind.USER_ANNOUNCEMENT
    announcement_to_open_session = announcement and (
        isinstance(plan, RelayAttempt) or isinstance(route, (CodexPaneRecipient, CodexSessionRecipient)))
    recipient: ClaudeRecipientIdentity | NoRelayReplyMailbox = mailbox
    if isinstance(plan, RelayAttempt):
        attempt = plan.message.claude_attempt
        assert isinstance(attempt, ClaudeDeliveryAttempt)
        recipient = attempt.recipient
        message = replace(message, claude_attempt=attempt)
        if not isinstance(recipient, RelayProcessRecipient):
            mailbox = recipient
    if options.director_release and not isinstance(route, RemoteDelivery):
        group_relay = options.director_release
        if not director_conversation_matches(group_relay.owner, options.to.removeprefix("session:"), membership):
            return Result("retry", "the director who owns the conversation changed")
        if not isinstance(plan, RelayAttempt):
            if isinstance(plan, SessionIdWithoutLiveRecipient) or director_generation_ended(group_relay.generation):
                return DirectorGenerationUnavailable("failed", "the original group recipient is unavailable")
            return Result("retry", "the group recipient's socket is unproved")
        attempt = plan.message.claude_attempt
        assert isinstance(attempt, ClaudeDeliveryAttempt)
        if (not isinstance(recipient, ConversationRecipient)
                or (attempt.pid, attempt.started) != (group_relay.generation.pid, group_relay.generation.started)):
            return DirectorGenerationUnavailable("failed", "the original group recipient is unavailable")
        bound = replace(attempt, director_group=group_relay)
        message = replace(message, claude_attempt=bound)
        plan = RelayAttempt(replace(plan.message, claude_attempt=bound))
    native_address = conversation_recipient(mailbox).address if not isinstance(mailbox, NoRelayReplyMailbox) else ""
    typed_recipient = (claude_route or isinstance(route, RemoteDelivery)) and not isinstance(recipient, NoRelayReplyMailbox)
    attempt_recipient = StableRecipient(
        _claude_recipient_key(recipient) if typed_recipient and not isinstance(recipient, NoRelayReplyMailbox)
        else f"staff:{member.id}" if isinstance(member, staff.StaffRow) else options.to)
    stable = (StableRecipient(options.recipient_identity.name)
              if isinstance(options.recipient_identity, LogicalRecipientIdentity) else attempt_recipient)
    window = (timedelta(minutes=options.repeat_minutes) if options.repeat_minutes is not None
              else emergency_lifetime() if emergency else None)
    if key and ordinary_review(options):
        session = (conversation_recipient(mailbox).conversation
                   if isinstance(plan, RelayAttempt) and not isinstance(mailbox, NoRelayReplyMailbox) else worker_session(route))
        missed = retry_missed_review(key, stable.value, attempt_recipient.value, session, retry_words=options.retry_words)
        if isinstance(missed, UnreadableReviewQueue):
            reason = "The retry deadline passed."
            entry = _queue_entry(replace(message, to=attempt_recipient.value), reason, started)
            entry["review_notice"] = missed.notice
            target = kept_member(staff.StaffId(attempt_recipient.value.removeprefix(STAFF_PREFIX)))
            record_once("group-delay:" + missed.notice)
            _ = review_alert(target, entry, missed.copies)
            return Result("retry", "Delivery remains unconfirmed.", not_arrived=reason)
        if isinstance(missed, StoppedReview):
            target = missed.mailbox
            enqueue(replace(message, to=target, review_queue_recipient=stable.value), REPEAT_KEPT, started,
                    recipient=StableRecipient(target), membership=membership, order=new_queue_order(),
                    kept_after_busy=True)
            _ = review_hold.request_kept_delivery(staff.StaffId(target.removeprefix(STAFF_PREFIX)))
            return Result("retry", "Delivery remains unconfirmed.", not_arrived="Delivery copy limit reached.")
        if isinstance(missed, RepeatPending):
            return Result("retry", "Delivery remains unconfirmed.", not_arrived=missed.reason)
        if missed:
            urgent_wait.not_arrived = missed
    message = with_staff_session_aliases(message, recipient, membership, window)
    director = _receiving_director(route, recipient, member, membership)
    wait = review_hold.batch_wait(director.kind) if isinstance(director, staff.StaffRow) else review_hold.NoBatchWait.DIRECT
    director_group = (isinstance(director, staff.StaffRow) and director.kind in ("unit", "showrunner")
                      and not raw_socket and not batch_delivery and not options.director_release and not announcement)
    batch_guard: repeat_guard.Decision | None = None
    batch_key = review_hold.BatchRecipientKey(str(director.id)) if isinstance(director, staff.StaffRow) else None
    if options.director_release and isinstance(director, staff.StaffRow):
        _ = delivery_access.enter_context(review_hold.pause_lock(director.id, timeout=0))
        if isinstance(current_director_hold(director.id), review_hold.DirectorPauseHold):
            return Result("retry", "the director paused during group release")
        if (wait is review_hold.BatchWait.WHILE_TYPING and batch_key is not None and isinstance(plan, RelayAttempt)
                and review_hold.typing_recent(batch_key, started.timestamp())):
            return Result("retry", "nate is typing in the showrunner's session")
    if isinstance(director, staff.StaffRow) and isinstance(wait, review_hold.BatchWait):
        message = replace(message, producer_repeat_aliases=(staff_queue_key(director.id),))
    pause_delivery = PauseDelivery.ORDINARY if options.urgent or announcement_to_open_session else _pause_delivery(message)
    keyed_pause = pause_delivery in (PauseDelivery.CONTINUATION, PauseDelivery.FOLLOWUP)
    waits_for_input = False
    ordinary_delivery = (not announcement and not batch_delivery and not options.director_release
                         and pause_delivery is PauseDelivery.ORDINARY)
    key_check = partial(staff_key_before_wait, message, options, director, recipient, attempt_recipient,
                        stable, window, started, eligible=ordinary_delivery)
    report = partial(report_routed_send, options, message, plan, started, native_address=native_address, fixed=fixed)
    urgent_producer = (ordinary_delivery and options.kept_entry is None and wait is review_hold.BatchWait.GROUP
                       and (options.urgent or text.startswith(review_hold.URGENT_PREFIX)))
    urgent_wait.before_delivery = urgent_producer
    deadline = urgent_wait.deadline

    def queue_claude(queued: Message, result: Result, mailbox: ClaudeMailbox, order: QueueOrder | LegacyQueueOrder,
                     *, attempted: bool = False, initial_receipt: RelayTranscriptReceipt | None = None,
                     generation: session_staff.ProvedProcessGeneration | NoQueuedProcessGeneration = NO_QUEUED_PROCESS_GENERATION) -> Result:
        kept = result.outcome == "kept" or (result.outcome == "queued" and (
            ordinary_delivery or isinstance(plan, SessionIdWithoutLiveRecipient)))
        if kept and (no_notice := reply_without_notice(message, started, membership)) is not None:
            return no_notice
        save = enqueue
        if kept and isinstance(producer_release, review_hold.ReservedMessageBatch):
            authors, complete = director_notice_recipients(producer_release.messages, membership)
            addresses = [staff_queue_key(author) for author in authors]
            if not complete:
                addresses.append("owner")
            save = partial(enqueue, notice_targets=" ".join(addresses))
        save(replace(queued, to=stable_mailbox_key(mailbox), review_queue_recipient=stable.value), result.detail, started,
             order=order, membership=membership, mailbox=mailbox, generation=generation,
             kept_after_busy=kept, attempted=attempted, initial_receipt=initial_receipt, after_stop=stopped_result(options.result_context))
        _save_transport_proof(queued.acceptance, "rejected")
        if kept and initial_receipt is not None:
            _ = notices.callback(review_hold.request_kept_delivery, kept_identity(mailbox))
        elif kept:
            _ = review_hold.request_kept_delivery(kept_identity(mailbox))
        return result

    def keep_for_retry(result: Result) -> Result:
        if not isinstance(result, (ExhaustedRelayDelivery, UnconfirmedRepeatDelivery)):
            return result
        if options.kept_entry is not None:
            # A kept receipt must not confirm itself before the next attempt.
            return Result("pending", "The message remains in the recipient queue.")
        if not _can_keep_transport(options, message, pause_delivery):
            return result
        if isinstance(recipient, RelayProcessRecipient):
            target = recipient.reply_to
        else:
            target = recipient
        if isinstance(target, NoRelayReplyMailbox):
            return result
        reason = "The relay received no receipt. The recipient queue has the message."
        message.acceptance.start()
        if isinstance(result, UnconfirmedRepeatDelivery):
            reason = REPEAT_KEPT
            if isinstance(director, staff.StaffRow) and key and key.startswith("worker-completion:"):
                target = StaffClaudeRecipient(director.id, conversation_recipient(target))
        elif isinstance(director, staff.StaffRow) and key and key.startswith("worker-completion:"):
            if (no_notice := reply_without_notice(message, started, membership)) is not None:
                return no_notice
            saved = keep_failed_worker_notice(director.id, sender, text, message.stamp, key)
            _save_transport_proof(message.acceptance, "rejected")
            return saved
        kept = queue_claude(message, QueuedHandoff("kept", reason), target, new_queue_order(),
                            attempted=isinstance(result, UnconfirmedRepeatDelivery))
        if kept.outcome == "failed":
            return kept
        if key is not None and (message.once_per_key or isinstance(target, ConversationRecipient)):
            with key_states() as states:
                state = states.get(key, {"last": {}})
                address = attempt_recipient.value
                marker = pending_deliveries(state).get(address)
                if marker and marker.get("relay_failed") and marker["started"] <= started.isoformat():
                    release_postmaster_claim(state, address, marker)
                    state["last"][address] = started.isoformat()
                    save_key_handoff(state, address, started.isoformat(), HandoffWait.QUEUED, text_hash(message.text))
        return kept

    prior = urgent_wait.check_key(key_check) if urgent_producer else key_check()
    if prior is not None:
        return report(keep_for_retry(prior))
    if ordinary_delivery and options.kept_entry is None:
        release_legacy_before_send(route, recipient, membership)
    if keyed_pause and not isinstance(director, staff.StaffRow) and not isinstance(route, RemoteDelivery):
        return Result("failed", "the pause message requires a staff director")
    conversation_lock = delivery_access.enter_context(ExitStack())
    if (isinstance(director, staff.StaffRow) and not options.director_release and options.kept_entry is None
            and (key is not None or not announcement_to_open_session)):
        try:
            try:
                timeout = max(0.0, deadline - time.monotonic()) if urgent_producer and not urgent_wait.defer else options.timeout
                _ = conversation_lock.enter_context(review_hold.pause_lock(director.id, timeout=timeout))
            except TimeoutError as error:
                if (isinstance(route, (RecipientLookupFailed, RecipientClosed, RecipientAbsent))
                        and not isinstance(route, CodexClientAbsent)):
                    raise
                if (prior := key_check(after_wait=True)) is not None:
                    return report(keep_for_retry(prior))
                keeps = not batch_delivery and pause_delivery is PauseDelivery.ORDINARY
                if keeps and (no_notice := reply_without_notice(message, started, membership)) is not None:
                    return report(no_notice)
                return keep_after_busy_lock(message, options, director, membership, started, str(error), keeps=keeps)
            if urgent_producer:
                _ = conversation_lock.enter_context(review_hold.producer_release())
            current = staff.authority_snapshot().by_id(director.id)
            # Read the batch under the conversation lock, before a due release can remove it.
            if (ordinary_delivery and key and batch_key is not None and not message.once_per_key
                    and review_hold.producer_key_is_saved(batch_key, key, delivery_preview(message.text, urgent=urgent_producer))):
                return report(BatchHandoff("skipped", ONE_COPY_WAITS))
            waits_for_input = (
                wait is review_hold.BatchWait.WHILE_TYPING and batch_key is not None
                and not announcement_to_open_session and not batch_delivery and pause_delivery is PauseDelivery.ORDINARY
                and (review_hold.typing_recent(batch_key, now().timestamp()) or review_hold.has_producer_batch(batch_key)))
            if director_group:
                session = str(director.current_session)
                if (current is None or not isinstance(current.paused, staff.Active)
                      or isinstance(current.exited, staff.Exited)
                      or isinstance(current.resume_pending, staff.ResumePending)
                      or current.current_session != director.current_session or current.kind != director.kind):
                    with review_hold.try_director_release_locks():
                        release_director_batch_for_lifecycle(session)
                elif isinstance(plan, RelayAttempt) and pause_delivery is PauseDelivery.ORDINARY and not waits_for_input:
                    saved = director_batch_message(message, options, membership, started)
                    if isinstance(saved, review_hold.DirectorReviewMessage):
                        director_key = review_hold.BatchRecipientKey.director(session)
                        try:
                            _ = delivery_access.enter_context(review_hold.pause_lock(staff.StaffId(director_key.value)))
                            if confirmed_director_socket(plan, options.timeout):
                                result = keep_producer_send(message, director, stable, attempt_recipient, started, window,
                                                            urgent=False, wait=review_hold.BatchWait.DIRECTOR, saved=saved)
                            else:
                                result = None
                        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
                            print(f"director group for {session}: {one_line(str(error))}", file=sys.stderr)
                            result = None
                        if isinstance(result, Result):
                            address = f"session:{session}"
                            if not options.no_accounting:
                                log_attempt(options, replace(message, to=address), result, started)
                            if options.report_recipient:
                                print(f"SEND_RECIPIENT: {address}", file=sys.stderr)
                            return result
                        if isinstance(result, DirectorBatchFallback):
                            batch_guard = result.repeat
                            message = replace(message, key=result.receipt, once_per_key=True)
                        else:
                            batch_guard = result
            if keyed_pause:
                assert key is not None
                if current is not None and isinstance(current.paused, staff.Paused):
                    return Result("pending", f"{current.name} is paused")
                pending = current.resume_pending if current is not None else staff.NoPendingResume()
                if (current is None or isinstance(current.exited, staff.Exited)
                        or not isinstance(pending, staff.ResumePending)):
                    return StaleContinuation("refused", "the key does not match a pending resume continuation")
                files = review_hold.PauseFiles(current.id, pending.key)
                expected = files.continuation_key if pause_delivery is PauseDelivery.CONTINUATION else files.followup_key
                if key != expected:
                    return StaleContinuation("refused", "the key does not match a pending resume continuation")
                if pause_delivery is PauseDelivery.FOLLOWUP:
                    if not once_accepted(files.continuation_key):
                        return Result("pending", "the resume continuation has no receipt")
                    review_hold.complete_pause_transfers(files, files.followup_key, started.timestamp(), STATE)
                    followup = files.followup()
                    if isinstance(followup, review_hold.NoPauseFollowup):
                        return Result("skipped", ONCE_ACCEPTED)
                    message = replace(message, text=f"{review_hold.PAUSE_FOLLOWUP_NOTICE}{followup.path}.")
            pause_hold = (review_hold.director_pause(current, directory=STATE)
                          if current is not None else review_hold.NoDirectorPause())
            if pause_delivery is PauseDelivery.ORDINARY and key is not None and (
                    isinstance(pause_hold, review_hold.DirectorPauseHold) and key == pause_hold.continuation_key
                    or message.sender == "shutdown" and message.summary == "agents lifecycle"
                    and key.startswith(f"agents-resume:{director.id}:")):
                return StaleContinuation("refused", "the key does not match a pending resume continuation")
            if isinstance(pause_hold, review_hold.DirectorPauseHold):
                if pause_delivery is PauseDelivery.ORDINARY and not announcement_to_open_session:
                    if isinstance(member, staff.StaffRow) and member.id != director.id:
                        return Result("failed", "the pause recipient differs from the requested member")
                    if isinstance(wait, review_hold.BatchWait) and not batch_delivery:
                        batch_key = review_hold.BatchRecipientKey(str(director.id))
                        _ = release_producer_batch(batch_key)
                        if key is not None and review_hold.producer_key_is_saved(batch_key, key):
                            return BatchHandoff("skipped", ONCE_ACCEPTED if message.once_per_key else
                                                f"key {key!r} is already held for {director.name}")
                    evidence = recorded_delivery(replace(message, to=stable.value), window, started,
                                                 aliases=(attempt_recipient.value, destination), resume_key=pause_hold.continuation_key)
                    if isinstance(evidence, RepeatAccepted):
                        return evidence.skipped(review_delivery=options.review_delivery)
                    if isinstance(evidence, RepeatPending):
                        return Result("pending", evidence.reason)
                    if isinstance(producer_release, review_hold.ReservedMessageBatch):
                        message.acceptance.start()
                        source = (saved_batch.key if isinstance(saved_batch, LegacyReviewDelivery)
                                  else review_hold.BatchRecipientKey(str(director.id)))
                        with review_hold.read_and_format_review(source.state_path):
                            review_hold.transfer_batch_to_pause(source, producer_release, pause_hold, started.timestamp())
                        _save_transport_proof(message.acceptance, "accepted")
                        return PauseHandoff("kept", f"{director.name} is paused; held in {pause_hold.path}")
                    saved = review_hold.ReviewMessage(display, started.timestamp(),
                        delivery_preview(text, urgent=options.urgent), sender_native_id(stamp),
                        key=key or "", key_recipient=stable.value, once_per_key=options.once_per_key,
                        arrival_warning=message.message_kind is review_hold.SessionMessageKind.ARRIVAL_WARNING)
                    message.acceptance.start()
                    pause_hold.keep((review_hold.PauseHeldMessage.incoming(saved),), started.timestamp())
                    record_acceptance(replace(message, to=stable.value), started, wait=HandoffWait.RESUME,
                                      resume_key=pause_hold.continuation_key)
                    _save_transport_proof(message.acceptance, "accepted")
                    result = PauseHandoff("kept", f"{director.name} is paused; held in {pause_hold.path}")
                    address = f"{CODEX_PREFIX if isinstance(route, (CodexPaneRecipient, CodexSessionRecipient))
                                  else SESSION_PREFIX}{director.current_session}"
                    if not options.no_accounting:
                        log_attempt(options, replace(message, to=address), result, started)
                    if options.report_recipient:
                        print(f"SEND_RECIPIENT: {address}", file=sys.stderr)
                    return result
                if pause_delivery is PauseDelivery.CONTINUATION:
                    if not pause_hold.sealed_path.exists():
                        try:
                            review_hold.complete_pause_transfers(
                                pause_hold, pause_hold.continuation_key, started.timestamp(), STATE)
                        except (OSError, ValueError) as error:
                            return Result("pending", f"pause continuation: {error}")
                    if isinstance(pause_hold.stage, review_hold.AwaitingContinuation):
                        from scripts.lib import models_registry

                        queue_owner = (CodexQueueOwner(str(director.current_session))
                                       if models_registry.conversation_family(director) == "codex"
                                       else f"session:{director.current_session}")
                        _ = _pending(queue_owner, transfer=PauseQueueTransfer(director, pause_hold))
                    text = f"{text}\n\n{pause_hold.continuation_notice()}"
                    message = replace(message, text=text)
            elif pause_delivery is PauseDelivery.CONTINUATION:
                return Result("skipped", ONCE_ACCEPTED)
        except (OSError, ValueError) as error:
            if isinstance(route, RecipientLookupFailed) and not isinstance(route, CodexClientAbsent):
                return report(UnverifiedRecipient("failed", route.reason))
            if isinstance(route, (RecipientClosed, RecipientAbsent)):
                return route.as_result()
            if (isinstance(error, OSError) and error.errno in (errno.EBADF, errno.EAGAIN, errno.EINTR, errno.EBUSY)
                    and _can_keep_transport(options, message, pause_delivery)
                    and (not isinstance(member, staff.StaffRow) or member.id == director.id)):
                if (no_notice := reply_without_notice(message, started, membership)) is not None:
                    return report(no_notice)
                saved = keep_after_busy_lock(message, options, director, membership, started, str(error), keeps=True)
                return report(QueuedHandoff("kept", saved.detail))
            return _pause_error(destination, error)
    if isinstance(route, (RecipientClosed, RecipientAbsent)):
        if isinstance(route, RecipientClosed) and options.kept_entry is not None:
            return KeptRecipientOffline("retry", "the recipient closed")
        return route.as_result()
    if options.kept_entry is not None and isinstance(route, (QueuedStaffRecipient, ClaudeRecipient)):
        if isinstance(route, QueuedStaffRecipient) and route.incomplete_name_lookup:
            return Result("retry", "the roster is incomplete")
        if isinstance(plan, SessionIdWithoutLiveRecipient):
            if bounded_socket_fault(plan.socket_fault):
                return KeptLookupMiss("retry", plan.socket_fault)
            return KeptRecipientOffline("retry", "the director's session is not live" if isinstance(member, staff.StaffRow)
                                        else "the session is not live")
        if native_address and isinstance(sessions.session_liveness(native_address.removeprefix(SESSION_PREFIX)),
                                         sessions.SessionNotLive):
            # The live socket and the process check disagree. Resolve the route again before a handoff.
            return Result("retry", "the director's session is not live")
    if batch_delivery and not legacy_delivery and (not isinstance(director, staff.StaffRow)
                           or isinstance(wait, review_hold.NoBatchWait)
                           or isinstance(route, (QueuedStaffRecipient, RecipientLookupFailed, RemoteDelivery))
                           or isinstance(plan, SessionIdWithoutLiveRecipient)):
        return Result("retry", "the producer has no live local transport")
    if (options.kept_entry is None and not announcement_to_open_session and not batch_delivery and pause_delivery is PauseDelivery.ORDINARY
            and isinstance(director, staff.StaffRow) and batch_key is not None
            and not (isinstance(route, QueuedStaffRecipient) and route.incomplete_name_lookup)
            and (wait is review_hold.BatchWait.GROUP or wait is review_hold.BatchWait.WHILE_TYPING and waits_for_input)):
        urgent = options.urgent or text.startswith(review_hold.URGENT_PREFIX)
        with urgent_state_check() if urgent else nullcontext():
            join_group = (not urgent or urgent_wait.defer
                          or review_hold.has_producer_batch(batch_key) and urgent_joins_group(batch_key))
        if join_group:
            producer_recipient = (stable if isinstance(options.recipient_identity, LogicalRecipientIdentity)
                                  else StableRecipient(staff_queue_key(director.id)))
            urgent_wait.before_delivery = False
            result = keep_producer_send(message, director, producer_recipient, attempt_recipient, started, window,
                                        urgent=urgent, wait=wait,
                                        conversation=None if urgent_wait.defer else conversation_lock,
                                        saved=batch_message(message, producer_recipient, started, membership, urgent=urgent))
            assert isinstance(result, Result)
            address = f"{CODEX_PREFIX if isinstance(route, (CodexPaneRecipient, CodexSessionRecipient))
                          else SESSION_PREFIX}{director.current_session}"
            if not options.no_accounting:
                with review_hold.try_director_release_locks() if urgent and result.outcome == "kept" else nullcontext():
                    log_attempt(options, replace(message, to=address), result, started)
            if options.report_recipient:
                print(f"SEND_RECIPIENT: {address}", file=sys.stderr)
            return result
        message = replace(message, urgent=True)
    remote_member = (membership.by_current_session(mailbox.conversation)
                     if isinstance(mailbox, ConversationRecipient) else member)
    # The peer owns the queue and must answer each check of a held review.
    peer_window = isinstance(route, RemoteDelivery) and (
        ordinary_review(options) or isinstance(remote_member, staff.StaffRow) and base_kind(remote_member.kind) == "producer")
    legacy_aliases = () if typed_recipient else (destination, stable.value)
    if isinstance(director, staff.StaffRow) and isinstance(wait, review_hold.BatchWait):
        legacy_aliases = (*legacy_aliases, staff_queue_key(director.id))
    pane_aliases: tuple[str, ...] = ()
    if isinstance(route, CodexPaneRecipient):
        pane_aliases = (*legacy_aliases, attempt_recipient.value,
                        *(staff_queue_key(row.id) for row in membership.rows if row.current_session == route.thread_id))
    with urgent_state_check() if urgent_producer else nullcontext():
        order = new_queue_order() if options.to != USER else LEGACY_QUEUE_ORDER
    # An emergency push repeats on the phone until the user acknowledges it, it is retired, or it
    # expires: with no --repeat-minutes, a send with its key inside that lifetime is skipped.
    live = emergency and options.repeat_minutes is None
    # Held before the claim, so the resend with the template is not skipped by --repeat-minutes.
    action_text = options.action.text if isinstance(options.action, ActionRequired) else ""
    # An emergency push with no clear step would repeat after its cause is fixed: refused, not claimed.
    refused = emergency and not options.clears_when and not options.self_clearing
    held = None if refused else wrong_template(options, "\n".join((summary, text, action_text)))
    cold_check = options.clears_when if options.text_id == "github.keys_cold" else ""
    identity = replace(message, to=stable.value)
    push_identity = PushIdentity(sender, key, options.reference) if key is not None and message.to == USER else None
    postmaster_identity: Message = replace(message, to=attempt_recipient.value)
    # The producer's machine starts the repeat window when the batch arrives.
    recorded = ClaimGranted() if peer_window else reserve_postmaster_claim(postmaster_identity, started, options.timeout)
    if (isinstance(recorded, ClaimGranted) and key is not None and claude_route
            and isinstance(recipient, StaffClaudeRecipient)):
        recorded = _legacy_staff_reservation(key, recipient)
    if peer_window or not isinstance(recorded, ClaimGranted):
        claim_result = recorded
    elif (unproved_claude or isinstance(route, CodexPaneRecipient)
          or isinstance(options.recipient_identity, LogicalRecipientIdentity) and not emergency):
        aliases = ((route.claim_recipient.value, *pane_aliases) if isinstance(route, CodexPaneRecipient)
                   else legacy_aliases if unproved_claude else (postmaster_identity.to, *legacy_aliases))
        claim_result = (ClaimGranted() if refused or held is not None else
                        recorded_delivery(identity, window, started, live=live, aliases=aliases, push=push_identity,
                                          draining=options.kept_entry is not None))
    else:
        claim_result = ClaimGranted() if refused or held is not None else claim(
            message, attempt_recipient, window, started, delivery_limit=send_budget.seconds(options.timeout) if emergency else options.timeout,
            legacy_aliases=legacy_aliases, live=live, postmaster_recipient=postmaster_identity.to, clears_when=options.clears_when if emergency else cold_check,
            emergency=emergency,
            posted_on=options.scope.host if isinstance(options.scope, NamedMachine) else machine(),
            push=push_identity)
    log_route: Route = NO_CLAUDE_ROUTE
    guarded = batch_guard or repeat_guard.Decision()
    guard_attempt = (repeat_guard.Attempt(sender, attempt_recipient.value, text, machine(), started.timestamp(),
                                          repeat_guard_protected(message)) if batch_guard else None)
    submitted_copy = False
    # A timer retries the same message. Only a new send counts toward the repeat guard.
    if (batch_guard is None and pause_delivery is PauseDelivery.ORDINARY
            and not options.forwarded_kept
            and not (options.kept_handoff and isinstance(options.result_context, dict)
                     and options.result_context["role"] == "handoff")
            and (options.kept_entry is None or not active_kept(options.kept_entry))
            and not batch_delivery and not options.director_release
            and not refused and held is None and isinstance(claim_result, ClaimGranted)
            and not isinstance(route, (RecipientLookupFailed, RemoteDelivery))):
        guard_attempt = repeat_guard.Attempt(sender, attempt_recipient.value, text, machine(), started.timestamp(),
                                             repeat_guard_protected(message) or options.to == USER)
        guarded = repeat_guard.check(STATE / "repeats", guard_attempt)

    new_message_result: Result | None = None
    if refused:
        new_message_result = Result("refused", NO_CLEAR_STEP)
    elif held is not None:
        new_message_result = Result("held", held)
    elif isinstance(claim_result, RepeatAccepted):
        if options.once_per_key and key is not None:
            new_message_result = (Result("skipped", ONCE_ACCEPTED) if once_accepted(key)
                                  else Result("pending", claim_result.reason))
        else:
            new_message_result = claim_result.skipped(review_delivery=options.review_delivery)
    elif isinstance(claim_result, RelayTriesExhausted):
        new_message_result = ExhaustedRelayDelivery("failed", claim_result.reason)
    elif isinstance(claim_result, RepeatUnconfirmed):
        new_message_result = UnconfirmedRepeatDelivery("failed", claim_result.reason)
    elif isinstance(claim_result, RepeatCodexPanePending):
        new_message_result = Result("pending", claim_result.reason)
    elif isinstance(claim_result, RepeatPending):
        new_message_result = Result("retry" if options.review_delivery else "pending", claim_result.reason)
    elif guarded.held:
        if options.review_delivery and isinstance(route, CodexPaneRecipient):
            record_acceptance(identity, started, wait=HandoffWait.HELD)
        new_message_result = RepeatGuardHeld("held", f"{REPEAT_GUARD_DETAIL}copy {guarded.copies} held; owner notice queued")

    def deliver() -> Result:
        nonlocal claim_result, log_route, submitted_copy
        if (not isinstance(message.acceptance, StaffTransportAcceptance)
                and isinstance(route, (RemoteDelivery, UserDelivery, CodexPaneRecipient, CodexSessionRecipient,
                                       PaneWorkerRecipient))):
            message.acceptance.start()
        if isinstance(route, RecipientLookupFailed):
            from scripts.message import failed_lookup

            if (raw_socket and isinstance(plan, ClaudeRoutingFailed)
                    and isinstance(plan.failure, unit_lookup.ClaudeSocketAbsent)
                    and _can_keep_transport(options, message, pause_delivery)):
                if (no_notice := reply_without_notice(message, started, membership)) is not None:
                    return no_notice
                kept = _keep_relay_reply(replace(message, review_queue_recipient=stable.value), started, mailbox)
                record_acceptance(identity, started)
                return kept
            if (isinstance(route, CodexClientAbsent)
                    or route.temporary and ordinary_delivery and not options.skip_closed and not fixed):
                if options.kept_entry is not None:
                    return KeptLookupMiss("retry", route.reason)
                address = options.to
                if address.startswith((SESSION_PREFIX, CODEX_PREFIX)):
                    native_id = address.partition(":")[2]
                    known = membership.by_current_session(native_id) is not None or (
                        address.startswith(SESSION_PREFIX)
                        and any(item.record["sessionId"] == native_id for item in resolved.registry.entries))
                else:
                    known = isinstance(member, staff.StaffRow)
                    address = attempt_recipient.value
                unresolved = False
                if not known and address.startswith((SESSION_PREFIX, CODEX_PREFIX)):
                    with suppress(staff.StaffRefused):
                        _ = staff.native_id(address.partition(":")[2])
                        unresolved = True
                if (known or unresolved) and _can_keep_transport(options, message, pause_delivery):
                    if (no_notice := reply_without_notice(message, started, membership)) is not None:
                        return no_notice
                    message.acceptance.start()
                    enqueue(replace(message, to=address, review_queue_recipient=stable.value), route.reason, started,
                            recipient=StableRecipient(address), order=order, membership=membership,
                            kept_after_busy=True)
                    _save_transport_proof(message.acceptance, "rejected")
                    _ = review_hold.request_kept_delivery(staff.StaffId(address.removeprefix(STAFF_PREFIX)))
                    return QueuedHandoff("kept", route.reason, arrival=codex_daemon.ClientPresence.ABSENT
                                         if isinstance(route, CodexClientAbsent) else codex_daemon.ClientPresence.UNCHECKED)
            if not options.retains_body and options.failure_log is None and not options.no_accounting:
                _ = notices.callback(failed_lookup.report, sender, options.to, f"FAILED: {route.reason}")
            result = RecipientNotReached("failed", route.reason)
        elif isinstance(route, RemoteDelivery):
            forwarded = options._replace(selection=ForwardedConversation(route.address)) if route.selected_conversation else options
            result = remote(message, route.host, forwarded)
            if result.outcome == "absent" and isinstance(options.scope, LocalThenPeer):
                local = matching_recipients(options.to, LocalOnly(), observed, membership=membership, skip_closed=True)
                if not isinstance(local, RecipientAbsent):
                    result = Result("failed", f"cannot prove local absence of {options.to} after the peer lost its route")
        elif isinstance(route, UserDelivery):
            if isinstance(options.action, NoUserRecipient):
                raise AssertionError("a user message must state its action")
            result = user(message, options.need, options.action, options.timeout, answerable=options.answerable,
                          text_id=options.text_id, values=options.values, due=options.due, reference=options.reference,
                          remote_forward=isinstance(options.sender_origin, ForwardedSender),
                          silence_policy=options.silence_policy, user_asked=options.user_asked)
        elif isinstance(route, CodexPaneRecipient):
            named_staff = (isinstance(member, staff.StaffRow)
                           and not options.to.startswith((CODEX_PREFIX, SESSION_PREFIX)))
            logical_recipient = (stable.value if named_staff or isinstance(options.recipient_identity, LogicalRecipientIdentity)
                                 else "")
            result = deliver_codex(message, route, options.timeout, selection=options.selection,
                                   review_recipient=logical_recipient,
                                   pane_repeat=window, pane_aliases=pane_aliases)
        elif isinstance(route, CodexSessionRecipient):
            result = deliver_codex(message, route, options.timeout, selection=options.selection,
                                   review_recipient=stable.value,
                                   delivery_id=options.delivery_id if isinstance(owner, staff.StaffOwner) else "")
            if (isinstance(result, (UncertainRelayDelivery, RelayTransportFailure))
                    and _can_keep_transport(options, message, pause_delivery)):
                if (no_notice := reply_without_notice(message, started, membership)) is not None:
                    return no_notice
                submitted_copy = isinstance(result, UncertainRelayDelivery)
                address = f"codex:{route.thread_id}"
                queue_owner = staff_queue_key(owner.staff_id) if isinstance(owner, staff.StaffOwner) else address
                if (message.key or "").startswith(RESULT_HANDOFF) and stable.value.startswith(STAFF_PREFIX):
                    queue_owner = stable.value
                message.acceptance.start()
                enqueue(replace(message, to=address, review_queue_recipient=stable.value), result.detail, started,
                        recipient=StableRecipient(queue_owner), order=order, membership=membership,
                        kept_after_busy=True, attempted=isinstance(result, UncertainRelayDelivery))
                _ = review_hold.request_kept_delivery(staff.StaffId(queue_owner.removeprefix(STAFF_PREFIX)))
                # The local queue has the message. Release the delivery ID for a retry on the current owner.
                _save_transport_proof(message.acceptance, "rejected")
                result = QueuedHandoff("kept", result.detail, arrival=result.arrival)
            elif result.outcome == "failed" and not isinstance(result, UncertainRelayDelivery):
                _save_transport_proof(message.acceptance, "rejected")
        elif isinstance(route, QueuedStaffRecipient):
            if pause_delivery is not PauseDelivery.ORDINARY:
                return RecipientNotReached("failed", f"no live director answers to {route.name} ({route.session_id})")
            if route.incomplete_name_lookup:
                result = QueuedHandoff("kept", f"The roster is incomplete. The staff queue for {route.name} has the message.")
            else:
                result = Result("queued", f"no live Claude or Codex session answers to {route.name} ({route.session_id}),"
                                + " so it is kept for it")
            assert isinstance(plan, SessionIdWithoutLiveRecipient)
            message.acceptance.start()
            queued = replace(message, key=None) if message.review_batch and not message.once_per_key else message
            result = queue_claude(queued, result, plan.recipient, order)
        elif isinstance(route, PaneWorkerRecipient):
            batch_prompt = (LegacyWorkerBatchPrompt(key) if legacy_delivery and key is not None
                            else OrdinaryWorkerPrompt.SEND)
            # Only a receipt of the worker proves arrival. The holder gets the words as an alert.
            keep_review = (options.review_delivery and not options.once_per_key
                           and _can_keep_transport(options, message, pause_delivery))
            result = deliver_worker_text(route.row, membership, agent_text(message),
                                         sender=message.sender, timeout=options.timeout, selection=options.selection,
                                         skip_closed=options.skip_closed, batch_prompt=batch_prompt,
                                         acceptance=message.acceptance, announcement=announcement,
                                         handoff_key=(options.kept_entry["kept_receipt"]
                                                      if options.kept_entry and "kept_receipt" in options.kept_entry
                                                      else key if key and options.once_per_key else ""),
                                         retry_worker=(keep_review or options.kept_entry is not None
                                                       and options.kept_entry["reason"] in (WORKER_UNCONFIRMED, RUN_RESULT)))
            submitted = isinstance(result, WorkerMessageUnconfirmed)
            if submitted:
                count_worker_copy(options, worker_session(route), key if keep_review else None, stable.value)
            if (submitted and _can_keep_transport(options, message, pause_delivery)
                    or keep_review and result.outcome == "retry"):
                if (no_notice := reply_without_notice(message, started, membership)) is not None:
                    return no_notice
                submitted_copy = submitted
                worker_owner = staff_queue_key(route.row.id)
                if not submitted:
                    message.acceptance.start()
                enqueue(replace(message, to=worker_owner, review_queue_recipient=stable.value), WORKER_UNCONFIRMED, started,
                        recipient=StableRecipient(worker_owner), order=order, membership=membership,
                        kept_after_busy=True, attempted=submitted)
                _save_transport_proof(message.acceptance, "accepted" if submitted else "rejected")
                _ = review_hold.request_kept_delivery(route.row.id)
                if not submitted:
                    alert_worker_holder(route.row, message.key)
                result = QueuedHandoff("kept", f"The queue for {route.row.name} has the unconfirmed message." if submitted
                                       else f"The queue for {route.row.name} has the message. {result.detail}")
        else:
            claude_started = time.monotonic()
            def relay_and_queue(relay_message: Message, timeout: float, sent_at: str, entry_id: str) -> tuple[Message, Result]:
                if options.director_release:
                    timeout = operation_deadline.remaining(timeout)
                if not isinstance(relay_message.acceptance, StaffTransportAcceptance):
                    relay_message.acceptance.start()
                kept = options.kept_entry
                retry = kept is not None and "initial_receipt" in kept
                if retry:
                    reserve = min(1.0, operation_deadline.remaining() / 4)
                    transport = operation_deadline.within(worker_lifecycle.effective_deadline() - reserve)
                else:
                    transport = nullcontext()
                review = None
                attempt = relay_message.claude_attempt
                if (isinstance(attempt, ClaudeDeliveryAttempt) and not isinstance(attempt.recipient, RelayProcessRecipient)
                        and (key and ordinary_review(options) or kept and kept["key"] and "review_notice" in kept)):
                    proof = relay_body_receipt(relay_message, conversation_recipient(attempt.recipient).conversation, sent_at)
                    proof["claim_id"] = entry_id
                    if kept is not None:
                        review = ReviewCopy(kept["key"] or "", "", _saved_mailbox_key(kept), proof, kept.get("review_notice", ""))
                    else:
                        review = ReviewCopy(key or "", stable.value, stable_mailbox_key(attempt.recipient), proof)
                with transport, ExitStack() as scope:
                    if review:
                        _ = scope.callback(_review_copy.reset, _review_copy.set(review))
                    delivery_message, relayed_result = relay_socket(
                        relay_message, operation_deadline.remaining(timeout) if retry else timeout,
                        selection=options.selection,
                        pinned_generation=bool(options.director_release) or isinstance(owner, staff.StaffOwner))
                if review and review.count:
                    if isinstance(relayed_result, RecipientNotReached):
                        review.reject()
                    elif kept is not None:
                        kept["prior_copies"] = review.count
                elif (kept is not None and (retry or "review_notice" in kept) and not result_transport(kept)
                      and isinstance(relayed_result, UncertainRelayDelivery)):
                    proof = (relay_recovery_receipt(delivery_message, options, relayed_result, sent_at)
                             if "review_notice" in kept else None)
                    kept["prior_copies"] = record_copy([kept_attempt_key(kept)], _saved_mailbox_key(kept), proof=proof)
                if fixed and relayed_result.outcome == "sent":
                    attempt = delivery_message.claude_attempt
                    assert isinstance(attempt, ClaudeDeliveryAttempt) and isinstance(attempt.recipient, StaffClaudeRecipient)
                    return delivery_message, relayed_result._replace(receiver=attempt.recipient.current.address)
                nonlocal submitted_copy
                submitted = isinstance(relayed_result, UncertainRelayDelivery)
                submitted_copy = submitted
                if (submitted and isinstance(relay_message.acceptance, MovePromptAcceptance)
                        and ordinary_delivery and options.kept_entry is None):
                    relayed_result = MoveRelayQueued("kept", relayed_result.detail)
                elif (isinstance(relayed_result, (UncertainRelayDelivery, RelayTransportFailure, ReplacementPlanFailed))
                        and _can_keep_transport(options, relay_message, pause_delivery)):
                    relayed_result = QueuedHandoff("kept", relayed_result.detail)
                elif relayed_result.outcome != "queued":
                    if isinstance(relayed_result, (RecipientNotReached, RelayTransportFailure)):
                        _save_transport_proof(relay_message.acceptance, "rejected")
                    return delivery_message, relayed_result
                failure = RecipientNotReached if isinstance(relayed_result, RecipientNotReached) else Result
                if (fixed and relayed_result.outcome != "kept" or options.kept_entry is not None
                        or pause_delivery is not PauseDelivery.ORDINARY):
                    return delivery_message, failure("failed", relayed_result.detail)
                attempt = delivery_message.claude_attempt
                assert isinstance(attempt, ClaudeDeliveryAttempt)
                if options.director_release:
                    return delivery_message, relayed_result._replace(outcome="failed")
                queue_recipient = attempt.recipient
                if (isinstance(queue_recipient, RelayProcessRecipient)
                        and isinstance(queue_recipient.reply_to, ConversationRecipient)):
                    queue_recipient = queue_recipient.reply_to
                if isinstance(queue_recipient, RelayProcessRecipient):
                    if (no_notice := reply_without_notice(message, started, membership)) is not None:
                        return delivery_message, no_notice
                    return delivery_message, _keep_relay_reply(
                        replace(delivery_message, review_queue_recipient=stable.value), started, submitted=submitted)
                if isinstance(relay_message.acceptance, StaffTransportAcceptance):
                    relay_message.acceptance.start()
                initial = None
                if submitted:
                    session = conversation_recipient(queue_recipient).conversation
                    initial = review.proof if review and review.count else relay_body_receipt(delivery_message, session, sent_at)
                    if isinstance(relayed_result, MoveRelayQueued):
                        initial["wait_for_resume"] = True
                return delivery_message, queue_claude(delivery_message, relayed_result, queue_recipient, order,
                                                      attempted=submitted, initial_receipt=initial)

            def relay_with_claim(attempt: Message, timeout: float, entry_id: str) -> Result:
                nonlocal claim_result
                if postmaster_identity.once_per_key and postmaster_identity.key is not None:
                    attempt = replace(attempt, direct_relay_claim=DirectRelayClaim(
                        postmaster_identity.key, postmaster_identity.to, entry_id))
                # The claim clock rounds to seconds. Two relay attempts can start in the same second.
                if not attempt.review_batch and (ordinary_delivery or options.kept_entry is not None
                                                 or (attempt.key or "").startswith("worker-completion:")):
                    attempt = replace(attempt, delivery_id=attempt.delivery_id or entry_id)
                relay_started = datetime.now(timezone.utc).isoformat()
                delivered_message, relayed = relay_and_queue(attempt, timeout, relay_started, entry_id)
                batch_key = options.kept_entry["key"] if options.kept_entry else attempt.key
                if batch_key and batch_key.startswith("producer-batch:") and relayed.outcome == "sent":
                    review_hold.batch_event(STATE, batch_key, "relay", delivered_message.to, entry_id=entry_id)
                _finish_urgent_delivery(urgent_producer, conversation_lock)
                receipt = relay_recovery_receipt(delivered_message, options, relayed, relay_started)
                try:
                    completed = complete_postmaster_fallback(postmaster_identity, stable, entry_id, started, relayed, receipt=receipt)
                except review_hold.MessageStateBusy as error:
                    if options.director_release and relayed.outcome == "sent" and postmaster_identity.key:
                        raise DirectorReceiptBusy(postmaster_identity.key, delivered_message, error) from error
                    raise
                if isinstance(completed, RelayTriesExhausted):
                    claim_result = completed
                    return ExhaustedRelayDelivery("failed", completed.reason)
                if not completed:
                    claim_result = RepeatPending("a later send took the key")
                elif postmaster_identity.key is not None and isinstance(relayed, QueuedHandoff):
                    return RecordedQueuedHandoff(*relayed)
                elif postmaster_identity.key is not None and relayed.outcome in ("sent", "queued"):
                    return RecordedDeliveryAcceptance(*relayed)
                return relayed

            if isinstance(plan, SessionIdWithoutLiveRecipient):
                if pause_delivery is not PauseDelivery.ORDINARY:
                    return RecipientNotReached("failed", f"no live director answers to {plan.address}")
                result = Result(
                    "queued",
                    f"no live session answers to {plan.address}, so it is kept under that name",
                )
                message.acceptance.start()
                result = queue_claude(message, result, plan.recipient, order, generation=plan.generation)
                if isinstance(plan.generation, session_staff.ProvedProcessGeneration):
                    log_route = ClaudeRoute("queue", "unresolved", time.monotonic() - claude_started)
            else:
                assert isinstance(plan, RelayAttempt)
                live = records
                relay_message = replace(message, to=plan.message.to, claude_attempt=plan.message.claude_attempt,
                                        relay_membership=membership if announcement else None)
                postmaster_recipient = _postmaster_recipient(plan, live, membership)
                entry_id = postmaster.new_entry_id()
                urgent_wait.before_delivery = urgent_producer
                try:
                    if isinstance(postmaster_recipient, postmaster.RegisteredClaudeRecipient):
                        reservation = reserve_postmaster_claim(postmaster_identity, started, options.timeout, entry_id)
                    else:
                        reservation = _reserve_claude_delivery(postmaster_identity, started, options.timeout, entry_id,
                                                            direct_relay=True)
                except BaseException:
                    cancel_unpublished_postmaster_claim(postmaster_identity, entry_id)
                    raise
                urgent_wait.before_delivery = False
                if not isinstance(reservation, ClaimGranted):
                    claim_result = reservation
                    if isinstance(reservation, RelayTriesExhausted):
                        result = ExhaustedRelayDelivery("failed", reservation.reason)
                    elif isinstance(reservation, RepeatUnconfirmed):
                        result = UnconfirmedRepeatDelivery("failed", reservation.reason)
                    elif isinstance(reservation, RepeatAccepted):
                        result = reservation.skipped(review_delivery=options.review_delivery)
                    else:
                        result = Result("retry" if options.review_delivery else "pending", reservation.reason)
                elif isinstance(postmaster_recipient, postmaster.RegisteredClaudeRecipient):
                    try:
                        relay_message.acceptance.start()
                        delivery = postmaster.attempt(STATE, postmaster_recipient.session, message.sender, entry_id,
                                                      delivered_text(message, entry_id), live,
                                                      reply_identity=sender_native_id(message.stamp), membership=membership,
                                                      deadline=(time.monotonic() + operation_deadline.remaining(options.timeout)
                                                                if options.director_release else claude_started + options.timeout),
                                                      publish=partial(publish_postmaster_entry, postmaster_identity, entry_id,
                                                                      selection=options.selection, session=postmaster_recipient.session),
                                                      resolve=partial(record_postmaster_result, postmaster_identity, entry_id))
                    except BaseException:
                        cancel_unpublished_postmaster_claim(postmaster_identity, entry_id)
                        raise
                    if isinstance(delivery, postmaster.Delivered):
                        _save_transport_proof(relay_message.acceptance, "accepted")
                        completed = finish_postmaster_claim(postmaster_identity, entry_id, delivery, recipient=stable)
                        if options.director_release and not completed:
                            claim_result = RepeatPending("a later send took the key")
                            result = Result("pending", claim_result.reason)
                        else:
                            result = Result("sent", f"postmaster; {'verbatim' if delivery.verbatim else 'NOT VERBATIM'}; "
                                            + f"session:{postmaster_recipient.session['sessionId']}")
                            if postmaster_identity.key is not None:
                                result = RecordedDeliveryAcceptance(*result)
                        log_route = ClaudeRoute("postmaster", "delivered", time.monotonic() - claude_started)
                    elif isinstance(delivery, postmaster.DeliveryUnconfirmed):
                        result = UnconfirmedPostmasterDelivery("failed", POSTMASTER_UNCONFIRMED)
                        log_route = ClaudeRoute("postmaster", "claimed-no-result", time.monotonic() - claude_started,
                                                PendingPostmasterClaim(entry_id, postmaster_recipient.session))
                    else:
                        if finish_postmaster_claim(postmaster_identity, entry_id, delivery, recipient=stable):
                            result = relay_with_claim(relay_message, max(1.0, options.timeout - delivery.seconds), entry_id)
                            log_route = ClaudeRoute("relay", delivery.reason, time.monotonic() - claude_started)
                        else:
                            reason = "a later send took the key; no relay or queued copy was started"
                            claim_result = RepeatPending(reason)
                            result = Result("failed", reason)
                else:
                    result = relay_with_claim(relay_message, options.timeout, entry_id)
                    log_route = ClaudeRoute("relay", "unresolved", time.monotonic() - claude_started)
        return result

    urgent_wait.before_delivery = False
    result = new_message_result if new_message_result is not None else deliver()
    save_kept_arrival(options.kept_entry, result)
    if (guard_attempt is not None and guarded.copies and not guarded.held and not submitted_copy
            and result.outcome not in ("sent", "pending")
            and not isinstance(result, (UncertainRelayDelivery, WorkerMessageUnconfirmed))):
        repeat_guard.cancel(STATE / "repeats", guard_attempt)
    result = keep_for_retry(result)
    _finish_urgent_delivery(urgent_producer, conversation_lock)
    if keyed_pause and key is not None and isinstance(director, staff.StaffRow) and result.outcome == "sent":
        record_once(key)
        for source in review_hold.review_file_keys(director.id):
            try:
                with review_hold.read_and_format_review(source.state_path):
                    review_hold.record_resumed_producer_batches(
                        source, now().timestamp(), STATE, schedule=not isinstance(source, review_hold.LegacyReviewHoldKey))
            except review_hold.ReviewFileError as error:
                review_hold.report_review_error(error)
    if result.outcome == "sent" and message.key is not None and options.kept_entry is None:
        addresses = ((native_address,) if isinstance(plan, RelayAttempt) and native_address
                     else () if isinstance(plan, RelayAttempt)
                     else tuple(dict.fromkeys((message.to, options.to))))
        for address in addresses:
            _ = remove_queued_key(address, message.key, recipient=attempt_recipient, order=order,
                                  membership=membership, push=push_identity)
    if (not peer_window and isinstance(options.recipient_identity, LogicalRecipientIdentity)
            and not emergency and not isinstance(route, CodexPaneRecipient)):
        if (not refused and held is None and isinstance(claim_result, ClaimGranted)
                and not isinstance(result, RecordedDeliveryAcceptance)
                and (result.outcome in {"sent", "queued", "kept", "replaced", "skipped"}
                     or options.review_delivery and isinstance(result, RepeatGuardHeld))):
            record_acceptance(identity, started, push=push_identity, wait=result_wait(result))
    elif not peer_window and not isinstance(route, CodexPaneRecipient):
        # An undelivered emergency releases its claim for a later attempt.
        # Other queued or kept messages retain their claims until delivery.
        # A copy the repeat guard holds keeps its claim, so the key window skips the next copies.
        guard_held = isinstance(result, RepeatGuardHeld) and not emergency
        if (key is not None and not refused and not unproved_claude and held is None and not guard_held
                and isinstance(claim_result, ClaimGranted)
                and not isinstance(result, (UncertainRelayDelivery, WorkerMessageUnconfirmed))
                and ((emergency and result.outcome != "sent")
                     or result.outcome in {"failed", "refused", "held", "pending", "closed", "absent"})):
            if push_identity is None:
                _forget_delivery(key, attempt_recipient.value, started)
            else:
                forget_sent(push_identity, started)
        elif (key is not None and not refused and held is None and isinstance(claim_result, ClaimGranted)
              and not isinstance(result, RecordedDeliveryAcceptance)
              and (guard_held or result.outcome in {"sent", "queued", "kept", "replaced", "skipped"})):
            accept_sent(key, attempt_recipient.value, started, delivered=result.outcome == "sent", push=push_identity,
                        wait=result_wait(result))
    if message.to == USER and (result.outcome == "failed" or (result.outcome == "held" and isinstance(result.failure, FailedPush))):
        result = user_failure(message, options.action, result, options.need, options.text_id)
    return report_routed_send(options, message, plan, started, result, native_address=native_address,
                              fixed=fixed, log_route=log_route, peer_host=route.host if isinstance(route, RemoteDelivery) else "")


def report_routed_send(options: Options, message: Message, plan: RelayAttempt | SessionIdWithoutLiveRecipient | ClaudeRoutingFailed,
                       started: datetime, result: Result, *, native_address: str, fixed: bool,
                       log_route: Route = NO_CLAUDE_ROUTE, peer_host: str = "") -> Result:
    reported_to = native_address if isinstance(plan, SessionIdWithoutLiveRecipient) else message.to
    if isinstance(plan, RelayAttempt) and isinstance(plan.message.claude_attempt, ClaudeDeliveryAttempt):
        recipient = plan.message.claude_attempt.recipient
        if not isinstance(recipient, RelayProcessRecipient):
            reported_to = conversation_recipient(recipient).address
    if result.receiver and (fixed or peer_host and result.outcome in ("failed", "refused")):
        reported_to = result.receiver
    log_attempt(options, replace(message, to=reported_to), result, started, log_route, peer_host=peer_host)
    if options.report_recipient:
        print("SEND_RECIPIENT: " + (result.receiver or reported_to), file=sys.stderr)
    return result._replace(receiver="")


def repeat_notice_owner(sender: str) -> str:
    """Use the sender's showrunner or the owner notice duty."""
    membership = staff.snapshot()
    member = resolve_staff_recipient(sender, membership)
    if isinstance(member, NoStaffRecipient) or isinstance(member, staff.StaffRow) and base_kind(member.kind) in ("producer", "session"):
        return f"{STAFF_PREFIX}{message_notice_holder(membership).id}"
    if isinstance(member, RecipientLookupFailed):
        usage_error(member.reason)
    visited: set[staff.StaffId] = set()
    while base_kind(member.kind) != "showrunner":
        if isinstance(member.parent, staff.StaffRoot) or member.id in visited:
            usage_error(f"missing showrunner staff row for {sender!r}")
        visited.add(member.id)
        parent = membership.by_id(member.parent.id)
        if parent is None:
            usage_error(f"missing showrunner staff row for {sender!r}")
        member = parent
    return f"session:{member.current_session}"


def deliver_repeat_notice(state: repeat_guard.SenderState, notice: repeat_guard.Notice,
                          limits: repeat_guard.Limits) -> repeat_guard.NoticeOutcome:
    """Only the notifier invokes this slow path, outside every guard lock."""
    first = datetime.fromtimestamp(notice.first, timezone.utc).isoformat()
    last = datetime.fromtimestamp(notice.last, timezone.utc).isoformat()
    text = (f"Message flood from {state.sender} on {state.host}: {notice.copies} copies to "
            + f"{notice.receivers} sessions, first {first}, last {last}.\n"
            + f"Text: {notice.text}\nRepeated copies are held; distinct texts still arrive. Find the sender's cause.")
    try:
        owner = repeat_notice_owner(state.sender)
    except (conf.Unusable, staff.StaffRefused) as error:
        print(f"repeat notice {notice.kind}: {error}", file=sys.stderr)
        return "failed"
    arguments = [sys.executable, str(Path(__file__).resolve()), "--to", owner, "--from", repeat_guard.NOTICE_SENDER,
                 "--text", text]
    arguments += ["--key", "repeat:" + notice.id + ":" + notice.kind, "--repeat-minutes", "0"]
    code, out, err = run(arguments, "", limits.notice_timeout_seconds)
    result = send_outcome(code, out)
    if isinstance(result, ConfirmedSendOutcome):
        if result.header.outcome == "sent":
            return "delivered"
        if result.header.outcome in {"queued", "kept"}:
            return "queued"
    print(f"repeat notice {notice.kind}: {one_line(err or out)}", file=sys.stderr)
    # A skipped or replaced notice does not prove delivery of this notice.
    if isinstance(result, ConfirmedSendOutcome):
        return "unknown" if result.header.outcome in {"skipped", "replaced"} else "failed"
    return "unknown" if code is None or code <= 0 else "failed"


def attempt_repeat_notice(state: repeat_guard.SenderState, notice: repeat_guard.Notice,
                          limits: repeat_guard.Limits) -> repeat_guard.NoticeOutcome:
    """Discovery and delivery share one attempt budget in the supervised job group."""
    request = json.dumps({"state": asdict(state), "id": notice.id, "kind": notice.kind, "limits": asdict(limits)})
    code, out, err = run([sys.executable, str(Path(__file__).resolve()), "repeat-notice-attempt"],
                         request, limits.notice_timeout_seconds)
    outcome = out.strip()
    if code == 0 and outcome in ("delivered", "queued", "failed", "unknown"):
        if outcome in ("failed", "unknown") and (diagnostic := one_line(err)):
            repeat_guard.warn(f"notice attempt for {state.sender}: {diagnostic}")
        return outcome
    repeat_guard.warn("notice attempt: " + one_line(err or out or "interrupted"))
    return "unknown"


def parked_peer(entry: QueuedMessage) -> bool:
    return bool(entry.get("peer_host") and not entry.get("kept_after_busy") and entry.get("kept_id"))


@contextmanager
def recipient_release_budget(until: float = math.inf) -> Generator[None]:
    """Share one retry interval across the locks, receipt checks and sends for one recipient."""
    with (worker_lifecycle.operation_deadline(deadline=until, timeout=review_hold.batch_retry_seconds()) as deadline,
          review_hold.limit_message_wait(deadline)):
        yield


POSTMASTER_CHECK = "postmaster-check:"


def watch_postmaster_result(message: Message, route: Route) -> None:
    if not isinstance(route, ClaudeRoute) or route.claim is None:
        return
    identity = staff.StaffId(POSTMASTER_CHECK + route.claim.entry_id)
    path = STATE / "postmaster" / "outbox" / (route.claim.entry_id + ".watch")
    session = route.claim.session
    write_atomic(path, json.dumps({"session": session["sessionId"], "pid": session["pid"],
                                   "start": session.get("procStart", ""),
                                   "to": message.to, "from": message.sender, "key": message.key,
                                   "text": message.text, "summary": message.summary}), new_file_mode=0o600)
    _ = review_hold.request_kept_delivery(identity)


def watch_deadline(path: Path) -> float:
    return path.stat().st_mtime + conf.read("send").value("receipt_scan_max_seconds", conf.positive_whole, default=300)


def check_postmaster_result(identity: staff.StaffId) -> bool:
    """The reader owns recovery. This timer checks only the original receipt."""
    entry_id = identity.removeprefix(POSTMASTER_CHECK)
    if not re.fullmatch(r"[0-9a-f]{32}", entry_id):
        return True
    path = STATE / "postmaster" / "outbox" / (entry_id + ".watch")
    with kept_turn(identity) as acquired:
        if not acquired:
            return False
        try:
            saved = as_dict(loads(path.read_text()))
        except FileNotFoundError:
            # The original reader notice remains the only evidence.
            review_hold.clear_kept_mark(identity)
            return False
        receipt = postmaster.receipt(STATE, entry_id)
        pid = saved.get("pid")
        unresolved = (isinstance(receipt, postmaster.ResultPending) or not isinstance(pid, int)
                      or postmaster.receipt_has_recipient_fields(receipt) and not postmaster.receipt_matches_recipient(
                          receipt, as_str(saved.get("session")), pid, as_str(saved.get("start"))))
        key = saved.get("key")
        message = Message(as_str(saved.get("to")), as_str(saved.get("from")), as_str(saved.get("summary")),
                          as_str(saved.get("text")), key if isinstance(key, str) else None)
        if unresolved:
            if now().timestamp() < watch_deadline(path):
                return False
            # The initial send already gave the body to the reader.
            log(message, Result("kept", f"Postmaster did not confirm {entry_id}. The reader retains the message."),
                now(), kept_event="reader", require_saved=True)
        elif not isinstance(receipt, postmaster.ResultPending) and receipt["outcome"] == "delivered":
            log(message, Result("sent", f"Postmaster confirmed delivery of {entry_id}."), now(),
                kept_event="delivered", require_saved=True)
        path.unlink()
        review_hold.clear_kept_mark(identity)
        return True


def take_kept_request(identity: staff.StaffId) -> bool:
    request, _ = review_hold.release_request(review_hold.kept_command(identity))
    try:
        queued = request.stat().st_mtime_ns
        request.unlink()
    except OSError:
        # The inbox drain owns the retry count and the final error row.
        return False
    log_release_wait(identity, None, f"deliver-kept: {request.name}", None, inbox_ns=queued)
    return True


def release_kept(identity: staff.StaffId, retries: dict[staff.StaffId, float] | None, *, ready: bool = False) -> None:
    """An unlock or turn end takes priority over the fallback timer."""
    with recipient_release_budget():
        release_kept_mailbox(identity, retries, ready=ready)


def mailbox_wake(owner: str, at: float, ordinary_at: float, delay: float) -> float:
    # Discard the unlocked observations if a row needs a claim.
    probe = MailboxRetrySchedule(owner, at, ready=False, ordinary_at=ordinary_at, delay=delay)
    try:
        return probe.recover(check_turns=True)
    except review_hold.BATCH_READ_ERRORS:
        return at


def release_kept_mailbox(identity: staff.StaffId, retries: dict[staff.StaffId, float] | None, *, ready: bool) -> None:
    at = now().timestamp()
    first_delay = 60.0
    owner = identity if identity.startswith((SESSION_PREFIX, CODEX_PREFIX, "peer:")) else staff_queue_key(identity)

    schedule = MailboxRetrySchedule(owner, at, ready)
    path = review_hold.kept_marker(identity).with_suffix(".retry")
    expiry = math.inf
    try:
        peer = identity.startswith("peer:")
        parked = peer and any(isinstance(row, ReadableQueueRow) and parked_peer(row.message)
                              for row in _read_queue_rows(queue_path(identity), claims_needed=False))
        if path.exists():
            schedule.ordinary_at, schedule.delay = map(float, path.read_text().split())
            check = identity.startswith((POSTMASTER_CHECK, RELAY_REPLY_PREFIX))
            if (parked or check and not ready) and schedule.ordinary_at > at:
                if retries is not None:
                    retries[identity] = schedule.ordinary_at
                return
        if identity.startswith(POSTMASTER_CHECK):
            finished = check_postmaster_result(identity)
            if not finished:
                watch = STATE / "postmaster" / "outbox" / (identity.removeprefix(POSTMASTER_CHECK) + ".watch")
                try:
                    expiry = watch_deadline(watch)
                except FileNotFoundError:
                    finished = True
        elif identity.startswith(RELAY_REPLY_PREFIX):
            reply = STATE / "unresolved-replies" / (identity.removeprefix(RELAY_REPLY_PREFIX) + ".jsonl")
            _recover_relay_reply(reply, now(), sessions.read_registry())
            finished = not reply.exists()
            if not finished:
                rows = _read_queue_rows(reply)
                if len(rows) == 1 and isinstance(rows[0], ReadableQueueRow):
                    expiry = datetime.fromisoformat(rows[0].message["time"]).timestamp() + 15 * 60
        elif parked:
            finished = transfer_parked_peer(identity)
        else:
            if not ready:
                wake = mailbox_wake(owner, at, schedule.ordinary_at, schedule.delay)
                if at < wake < math.inf:
                    if retries is not None:
                        retries[identity] = wake
                    return
            token = _mailbox_retries.set(schedule)
            try:
                delivery = deliver_kept(identity)
                while schedule.due and time.monotonic() < worker_lifecycle.effective_deadline():
                    remaining = len(schedule.due)
                    following = deliver_kept(identity)
                    if isinstance(following, KeptBatchRetry) or not delivery:
                        delivery = following
                    if len(schedule.due) == remaining:
                        break
            finally:
                _mailbox_retries.reset(token)
                if schedule.due:
                    expiry = min(expiry, at + 1)
                expiry = min(expiry, schedule.earliest_deferred)
            if isinstance(delivery, KeptBatchRetry):
                first_delay = min(first_delay, review_hold.batch_retry_seconds())
                finished = False
            else:
                finished = not delivery and not review_hold.kept_marker(identity).exists()
            if schedule.retained or schedule.due or schedule.earliest_deferred < math.inf:
                review_hold.mark_kept(identity)
                finished = False
            if not finished and not schedule.started:
                _ = schedule.recover()
            if finished and peer and any(parked_peer(item) for item in read_queue(queue_path(identity))):
                # The delivery timer ends. Start the transfer timer at its first interval.
                schedule.delay = 0.0
                finished = False
        if finished:
            path.unlink(missing_ok=True)
            if retries is not None:
                _ = retries.pop(identity, None)
            return
    except (*review_hold.BATCH_READ_ERRORS, staff.StaffRefused, subprocess.SubprocessError, SystemExit) as error:
        try:
            _ = schedule.recover()
        except (*review_hold.BATCH_READ_ERRORS, staff.StaffRefused, subprocess.SubprocessError, SystemExit):
            schedule.ordinary = True
            schedule.result_at = at + 30
        report_release_error(identity, f"kept release: {identity}: {error}")
    if retries is not None:
        # Keep the two numbers on disk for main. Each result stores its own deadline in the claim.
        if not schedule.ordinary and schedule.result_at < math.inf:
            schedule.ordinary_at, schedule.delay = schedule.result_at, 0.0
        elif ready or schedule.notice_attempted or schedule.ordinary_at <= at:
            schedule.delay = min(schedule.delay * 2 or first_delay, 240.0, conf.read("send").number("session_batch_minutes") * 60)
            schedule.ordinary_at = at + schedule.delay
        retries[identity] = max(at + 1, min(schedule.ordinary_at, schedule.result_at, schedule.notice_at, expiry))
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_atomic(path, f"{schedule.ordinary_at} {schedule.delay}")


def retry_busy_message_state(key: review_hold.BatchRecipientKey, result: Result, previous_session: str = "",
                             *, scan: bool = False, report_each_conversation: bool = False) -> Result:
    if not isinstance(result, BatchMessageStateBusy):
        return result
    limit = worker_lifecycle.effective_deadline(time.monotonic() + review_hold.batch_retry_seconds())
    # Keep a part of the time for the report of the late messages.
    deadline = limit - min(1.0, (limit - time.monotonic()) / 4)
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            with review_hold.lock_message_state(STATE, timeout=remaining):
                pass
        except review_hold.MessageStateBusy:
            break
        if time.monotonic() >= deadline:
            break
        # A previous attempt can replace the timer. Read the reservations again.
        token = _repeats_busy_release.set(True)
        try:
            with operation_deadline.within(deadline):
                if scan:
                    result = release_director_batch(key.value.removeprefix(review_hold.DIRECTOR_BATCH_PREFIX), schedule=False)
                else:
                    result = release_producer_batch(key, worker=True, previous_session=previous_session)
        finally:
            _repeats_busy_release.reset(token)
        if not isinstance(result, BatchMessageStateBusy):
            break
        # The lock can be free at each check and busy again during each release.
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(file_lock.LOCK_RETRY_SECONDS, remaining))
    if result.outcome in ("kept", "retry") and time.monotonic() >= deadline and not isinstance(result, DirectorBatchLockBusy):
        # The deadline can end a repeat with a plain timeout. The release is not finished.
        result = DirectorBatchLockBusy(*result)
    if isinstance(result, DirectorBatchLockBusy) and key.value.startswith(review_hold.DIRECTOR_BATCH_PREFIX):
        session = key.value.removeprefix(review_hold.DIRECTOR_BATCH_PREFIX)
        # The first attempt cannot report a conversation that becomes busy or late during the repeats.
        with (suppress(TimeoutError), operation_deadline.within(limit),
              review_hold.try_director_release_locks(wait_for_message_state=True)):
            for conversation in late_report_sessions(session) if report_each_conversation else (session,):
                report_overdue_messages(review_hold.BatchRecipientKey.director(conversation))
        return RepeatedReleaseBusy(*result)
    return result


def late_report_sessions(session: str) -> tuple[str, ...]:
    """Name each conversation of the release. An unreadable group must not stop the report of this one."""
    try:
        return director_group_sessions(session, timer=True)
    except (OSError, ValueError, staff.StaffRefused):
        return (session,)


def release_owner(key: review_hold.BatchRecipientKey) -> str:
    if key.value.startswith(review_hold.DIRECTOR_BATCH_PREFIX):
        with suppress(*review_hold.BATCH_READ_ERRORS):
            owner = review_hold.reservation_snapshot(key).director_owner
            if not isinstance(owner, review_hold.NoDirectorBatchOwner):
                return owner
    return key.value


@dataclass(frozen=True)
class ScannedRelease:
    """A scan can find work that has no request file."""
    key: tuple[str, str]
    run: Callable[[], None]

    def __call__(self) -> None:
        self.run()


ReleaseGroups = dict[str, list[Callable[[], None]]]


@contextmanager
def release_turn(owner: str, until: float) -> Generator[bool]:
    """A worker past its lifetime can still release this recipient. Wait until it finishes."""
    while True:
        with delivery_turn(Message(owner, "", "", "", "release-turn", sent_header="")) as acquired:
            if acquired or time.monotonic() >= until:
                yield acquired
                return
        time.sleep(file_lock.LOCK_RETRY_SECONDS)


def run_release_groups(groups: ReleaseGroups, *, wake: int | None = None,
                       collect: Callable[[], ReleaseGroups] | None = None, expires: float = math.inf,
                       retire: Callable[[], None] | None = None) -> None:
    """Give each recipient one ordered list and preserve the caller's operation deadline."""
    if not groups:
        return
    with ThreadPoolExecutor(max_workers=1) as reader:
        token = _absence_cycle.set(AbsenceCycle(reader))
        try:
            _run_release_groups(groups, wake, collect, expires, retire)
        finally:
            _absence_cycle.reset(token)


def _run_release_groups(groups: ReleaseGroups, wake: int | None,
                        collect: Callable[[], ReleaseGroups] | None, expires: float,
                        retire: Callable[[], None] | None) -> None:
    until = worker_lifecycle.effective_deadline()

    def release(tasks: list[Callable[[], None]]) -> None:
        with operation_deadline.within(until):
            for task in tasks:
                task()

    if wake is None or collect is None:
        if len(groups) == 1:
            release(next(iter(groups.values())))
            return
        with ThreadPoolExecutor() as pool:
            jobs = [pool.submit(copy_context().run, release, tasks) for tasks in groups.values()]
            for job in jobs:
                job.result()
        return

    def release_owned(owner: str, tasks: list[Callable[[], None]]) -> None:
        with release_turn(owner, expires) as acquired:
            # Without the turn, a request stays on disk for the next worker. A scanned task has no request.
            release([task for task in tasks if acquired or isinstance(task, ScannedRelease)])

    # Keep requests for busy recipients on disk. Read them again when their turn ends.
    active: dict[str, Future[None]] = {}
    blocked: dict[str, dict[tuple[str, str], ScannedRelease]] = {}
    reader, writer = socket.socketpair()
    with reader, writer, ThreadPoolExecutor() as pool:
        writer.setblocking(False)

        def notify(_job: Future[None]) -> None:
            with suppress(BlockingIOError):
                _ = writer.send(b"x")

        while groups or active:
            for owner, tasks in groups.items():
                if owner in active:
                    saved = blocked.setdefault(owner, {})
                    for task in tasks:
                        if isinstance(task, ScannedRelease):
                            saved[task.key] = task
                    continue
                job = pool.submit(copy_context().run, release_owned, owner, tasks)
                active[owner] = job
                job.add_done_callback(notify)
            groups = {}
            remaining = expires - time.monotonic()
            if retire is not None and remaining <= 0 and not all(job.done() for job in active.values()):
                retire()
                retire = None
            ready, _, _ = select.select([wake, reader.fileno()] if remaining > 0 else [reader.fileno()], [], [],
                                        remaining if 0 < remaining < math.inf else None)
            if reader.fileno() in ready:
                _ = reader.recv(65536)
                for owner, job in tuple(active.items()):
                    if job.done():
                        job.result()
                        del active[owner]
            free = blocked.keys() - active.keys()
            if time.monotonic() < expires and (wake in ready or free):
                if wake in ready:
                    _ = os.read(wake, 65536)
                groups = collect()
            for owner in free:
                saved = blocked.pop(owner)
                tasks = groups.setdefault(owner, [])
                for task in tasks:
                    if isinstance(task, ScannedRelease):
                        _ = saved.pop(task.key, None)
                tasks.extend(saved.values())
                if not tasks:
                    del groups[owner]


def report_pause_files_without_reader() -> None:
    """Tell the holder of the message notices about each pause file that no staff member reads."""
    try:
        # The staff read can use the network. Most scans find no open file.
        paths = review_hold.pause_files_without_reader(staff.snapshot()) if review_hold.open_pause_files() else []
    except (OSError, ValueError, staff.StaffRefused) as error:
        report_release_error("pause files", f"release scan: pause files without a reader: {error}")
        return
    for path in paths:
        try:
            unreadable = ""
            try:
                contents, messages = review_hold.unreported_pause_messages(path)
            except FileNotFoundError:
                continue
            except (OSError, ValueError) as error:
                contents, messages, unreadable = "", "", str(error)
            if not messages and not unreadable:
                continue
            membership = staff.authority_snapshot()
            if (membership.completeness is not staff.StaffCompleteness.COMPLETE
                    or path not in review_hold.pause_files_without_reader(membership)):
                continue
            if unreadable:
                _ = keep_for_reader("a removed staff member", "send.py",
                                    f"Repair {path} on {machine()}. Then give each message to the owner of its work.",
                                    f"A pause file has no reader, and send.py cannot read it: {unreadable}.",
                                    f"pause-file:{path.name.partition('.')[0]}:unreadable", membership,
                                    context=OrdinaryMessage.ORDINARY)
                continue
            count = messages.count("<!-- review key ")
            entry = re.search(r"(?m)^\d+\. (.+)\n(?:   Sent: .*\n)?   Sender native id: .*\n   (.+)$", messages)
            first = f" The first new message is from {entry[1]}: “{_message_summary(entry[2])}”" if entry else ""
            _ = keep_for_reader("a removed staff member", "send.py",
                                f"Read {path} on {machine()}. Give each new message to the owner of its work.{first}",
                                f"The messages in a pause file have no reader. Number of new messages: {count}.",
                                f"pause-file:{path.name.partition('.')[0]}:{text_hash(contents)}", membership,
                                context=OrdinaryMessage.ORDINARY)
            review_hold.mark_pause_file_reported(path, contents)
        except (OSError, ValueError, staff.StaffRefused) as error:
            report_release_error("pause files", f"release scan: {path}: {error}")


def release_waiting_batches(retries: dict[staff.StaffId, float] | None = None, *,
                            respect_deadlines: bool = False, pending: set[Path] | None = None,
                            collect_into: ReleaseGroups | None = None) -> dict[staff.StaffId, float]:
    groups: ReleaseGroups = {} if collect_into is None else collect_into
    mailboxes: set[staff.StaffId] = set()

    def recover(identity: staff.StaffId) -> None:
        _ = take_kept_request(identity)
        release_kept(identity, retries)

    for path in (STATE / "unresolved-replies").glob("*.jsonl"):
        identity = staff.StaffId(RELAY_REPLY_PREFIX + path.stem)
        if pending and review_hold.release_request(review_hold.kept_command(identity))[0] in pending:
            continue
        groups.setdefault(identity, []).append(ScannedRelease(("recover", identity), partial(recover, identity)))
    # A direct scan has no wake pipe. Recover replies before scanning their destination queues.
    if collect_into is None and groups:
        run_release_groups(groups)
        groups.clear()
    socket_mailboxes: set[staff.StaffId] = set()
    for watch in (STATE / "postmaster" / "outbox").glob("*.watch"):
        mailboxes.add(staff.StaffId(POSTMASTER_CHECK + watch.stem))
    notices = restore_kept_notices(mailboxes, socket_mailboxes=socket_mailboxes)

    def mailbox(identity: staff.StaffId) -> None:
        ready = take_kept_request(identity)
        release_kept(identity, retries, ready=ready or (not respect_deadlines and identity not in socket_mailboxes))
        if identity in notices:
            notices[identity] = 0.0

    def batch(key: review_hold.BatchRecipientKey) -> None:
        reported = False
        try:
            with recipient_release_budget():
                acquired = review_hold.wait_for_release_turn(key)
                if acquired:
                    operation_deadline.check()
                    result = release_producer_batch(key, worker=True)
                    result = retry_busy_message_state(key, result)
                    if not isinstance(result, DirectorBatchLockBusy) and result.outcome in ("sent", "queued", "skipped", "kept"):
                        return
                    reported = isinstance(result, RepeatedReleaseBusy)
                if not reported:
                    report_overdue_messages(key)
                review_hold.renew_release_timer(key)
            if not acquired:
                log_busy_reservations(key, "The conversation lock is busy.")
        except TimeoutError:
            review_hold.enqueue_old_timer(key, "")
            log_busy_reservations(key, "The recipient reached its release time limit.")
        except (*review_hold.BATCH_READ_ERRORS, staff.StaffRefused) as error:
            report_release_error(key.value, f"release scan: {key.value}: {error}")

    for identity in sorted(mailboxes):
        if pending and review_hold.release_request(review_hold.kept_command(identity))[0] in pending:
            continue
        groups.setdefault(identity, []).append(ScannedRelease(("mailbox", identity), partial(mailbox, identity)))
    report_pause_files_without_reader()
    for key in review_hold.batches_without_timers():
        groups.setdefault(release_owner(key), []).append(ScannedRelease(("batch", key.value), partial(batch, key)))
    if collect_into is None:
        run_release_groups(groups)
    return notices


def release_requests(folder: Path, failed: dict[Path, tuple[int, int]] | None,
                     deferred: dict[Path, DeferredRelease] | None = None
                     ) -> Generator[tuple[Path, tuple[int, int] | OSError]]:
    for path in folder.glob("*.json"):
        try:
            info = path.stat()
        except FileNotFoundError:
            continue
        except OSError as error:
            prior = deferred.get(path) if deferred else None
            if prior is not None and prior.deadline > time.monotonic():
                continue
            yield path, error
            continue
        version = info.st_mtime_ns, info.st_ino
        if not failed or failed.get(path) != version:
            yield path, version


def release_inbox_batch(key: review_hold.BatchRecipientKey, args: list[str], owner_unit: str) -> None:
    unit = args[2] if len(args) == 3 else ""
    busy = ""
    try:
        if not review_hold.wait_for_release_turn(key):
            busy = "The conversation lock is busy."
            report_overdue_messages(key)
        else:
            operation_deadline.check()
            previous_session = args[3] if len(args) == 4 else ""
            if unit:
                result = release_batch_from_timer(key, unit)
            else:
                result = release_producer_batch(key, worker=True, previous_session=previous_session)
            result = retry_busy_message_state(key, result, previous_session, report_each_conversation=True)
            if isinstance(result, DirectorBatchLockBusy):
                busy = result.detail
    finally:
        # The winning service stays active. Its replacement can fire independently.
        if unit and (unit == owner_unit or "-worker-" not in unit):
            review_hold.renew_release_timer(key, unit)
        elif busy or args[2:] == [""]:
            review_hold.renew_release_timer(key)
        if busy:
            log_busy_reservations(key, busy)


class DeferredRelease(NamedTuple):
    version: tuple[int, int] | None
    deadline: float


def restore_release_request(request: Path, payload: str) -> tuple[int, int] | None:
    """Publish the retry only if a sender has not already replaced the request."""
    with prepared_replacement(request, payload, mode=0o600) as saved:
        info = saved.stat()
        try:
            os.link(saved, request)
        except FileExistsError:
            return None
        sync_folder(request.parent)
        return info.st_mtime_ns, info.st_ino


def unreadable_release_request(request: Path, version: tuple[int, int] | None, error: OSError,
                               deferred: dict[Path, DeferredRelease] | None, interval: float, *,
                               notify_unread: Callable[[str], None] | None = None) -> None:
    """Count failures across worker changes. A new request starts a new count."""
    if deferred is not None:
        deferred[request] = DeferredRelease(version, time.monotonic() + interval)
    counter = request.with_suffix(".attempts")
    try:
        if version is None:
            with suppress(OSError):
                info = os.lstat(request)
                version = info.st_mtime_ns, info.st_ino
        prefix = f"{version}:"
        attempts = 1
        try:
            previous = counter.read_text(encoding="utf-8")
            if previous.startswith(prefix):
                attempts += max(0, int(previous.removeprefix(prefix)))
        except (FileNotFoundError, ValueError):
            pass
        limit = conf.read("send").value("release_request_attempts", conf.positive_whole, default=3)
        if attempts < limit:
            write_atomic(counter, f"{prefix}{attempts}")
            print(f"release request: {request}: {error}", file=sys.stderr)
            return
        # Save the notice before removing the wake. The receipt survives a failed rename.
        receipt = text_hash(f"{request.name}:{version}")
        saved = request.with_suffix(f".{receipt}.invalid")
        detail = f"Cannot read {request} after {attempts} attempts. Check {saved}. {error}"
        if notify_unread:
            notify_unread(detail)
            _ = request.rename(saved)
        else:
            _ = save_failed_message(request.name, "send.py", detail, "Check the release request.", receipt)
            try:
                _ = request.rename(saved)
            finally:
                # The unreadable request can occupy the path for the reader's own wake.
                _ = review_hold.request_kept_delivery(PENDING_READER)
        if deferred is not None:
            _ = deferred.pop(request, None)
        if version is not None:
            try:
                info = os.lstat(saved)
            except OSError:
                info = None
            if info is not None and (info.st_mtime_ns, info.st_ino) != version:
                # A sender replaced the request before the rename. Preserve its wake.
                try:
                    os.link(saved, request)
                except FileExistsError:
                    pass
                saved.unlink()
                return
        report_release_error(request.name, detail)
        counter.unlink(missing_ok=True)
    except (*review_hold.BATCH_READ_ERRORS, staff.StaffRefused, SystemExit) as failure:
        if notify_unread:
            raise
        print(f"release request: {request}: {failure}", file=sys.stderr)


PEER_HEADER = re.compile(
    r"([^\n]*)\nSender native id: ([^\n]+?)(?:\nShown sender: ([^\n]+?))?"
    + r"(\nSent: [^\n]*?)?(?: · Delivery ID: ([0-9a-f]{32}))?(?=\n|$)")
PEER_RECEIPT = re.compile(r"\nBatch receipt: ([0-9a-f]{32})\s*\Z")


def transcript_peer(text: str, owner: str) -> Message | None:
    envelope = transcript_relay_envelope(text)
    if not envelope:
        return None
    body = envelope[1]
    header = PEER_HEADER.match(body)
    name = re.search(r' from-name="([^"]+)"', text[:envelope.start(1)])
    shown = header[3] if header else ""
    sender = name[1].removeprefix("relay/") if name else shown or "Claude"
    receipt = PEER_RECEIPT.search(body)
    delivery = header[5] if header else ""
    tag = delivery or (receipt[1] if receipt else text_hash(body)[:32])
    original = header[1] + body[header.end():] if header else body
    stamp: SenderStamp = UnavailableSender()
    if header:
        with suppress(ValueError):
            stamp = read_sender_stamp(header[2])
    return Message(owner, sender, original.partition("\n")[0], original, None, shown or sender,
                   stamp=stamp, sent_header=(header[4] or "") if header else "",
                   delivery_id=tag, kept_batch_text=bool(receipt and not delivery))


GROUP_ENTRY = re.compile(r"^(?=\d+\. [^\n]*\n   Sent: )", re.MULTILINE)
# send.py writes `Shown sender:`. cargo-courier writes `Sender:`.
# The body has no first line if the first line of the message is empty.
READ_HEADER = re.compile(r"(?:[^\n]*\n)?Sender native id: [^\n]+\n(?:Shown sender|Sender): ([^\n]+)")


def received_messages(session: str, sender: str, at: str) -> list[str]:
    """Find each message that the session read from this sender at this Sent time. A group gives only its entry.

    Each day matches. A Sent time of cargo-courier has a date, and a Sent time of send.py has none. The first line of
    each result gives the time of the transcript line.
    """
    name = re.compile(rf"(?<![\w-]){re.escape(sender)}(?![\w-])", re.IGNORECASE)
    sent = re.compile(rf"^\s*Sent: (?:\d{{4}}-\d{{2}}-\d{{2}} )?{re.escape(at)}\b", re.MULTILINE)
    found: dict[str, str] = {}
    for source in unread_sources(session):
        for line in transcripts.transcript_lines(source):
            if b"cross-session-message" not in line or at.encode() not in line:
                continue
            fields = transcripts.transcript_fields(line) or {}
            record = input_record(fields)
            if record is None or record[0] is not InputRecord.ARRIVED:
                continue
            read_at = ""
            with suppress(ValueError):
                read_at = shown_time(datetime.fromisoformat(as_str(fields.get("timestamp"))), labeled=True)
            for text in record[1]:
                envelope = transcript_relay_envelope(text)
                if not envelope:
                    continue
                body = envelope[1].strip()
                entries = GROUP_ENTRY.split(body)[1:]
                if not entries:
                    header = READ_HEADER.match(body)
                    entries = [body] if header and name.search(header[1]) else []
                else:
                    entries = [entry.strip() for entry in entries if name.search(entry.partition("\n")[0])]
                for entry in filter(sent.search, entries):
                    found[entry] = found.get(entry) or read_at
    return [f"Read: {read_at}\n{entry}" if read_at else entry for entry, read_at in found.items()]


def print_received(sender: str, at: str) -> int:
    session = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if not session:
        usage_error("received runs inside a Claude session")
    if not re.fullmatch(r"\d\d:\d\d", at):
        usage_error("usage: send.py received NAME HH:MM")
    try:
        messages = received_messages(session, sender, at)
    except (OSError, ValueError) as error:
        print(f"send.py: received: {error}", file=sys.stderr)
        return EXIT["failed"]
    if not messages:
        print(f"This session read no message from {sender} with the Sent time {at}.")
        return EXIT["failed"]
    print("\n\n---\n\n".join(messages))
    return 0


class MissingPreviousTranscript(FileNotFoundError):
    """The search covered every Claude account."""


def unread_sources(session: str) -> list[Path]:
    """Require a complete search before the worker can remove a request."""
    accounts, error = transcripts.discover_claude_config_dirs(check_deadline=operation_deadline.check)
    if error:
        raise OSError(str(error)) from error
    sources: set[Path] = set()
    for account in accounts:
        operation_deadline.check()
        with suppress(FileNotFoundError):
            for candidate in transcripts.claude_transcript_candidates(account, session):
                operation_deadline.check()
                with suppress(FileNotFoundError, NotADirectoryError):
                    sources.add(Path(os.path.realpath(transcripts.transcript_source(candidate), strict=True)))
    return sorted(sources)


def transfer_unread_notice(path: Path, owner: str, body: str, receipt: str, expires: float) -> None:
    """Keep the notice until the pending reader owns both the message and its wake."""
    with recipient_release_budget(expires):
        operation_deadline.check()
        _ = save_failed_message(owner, "send.py", body, "Check unread message recovery.", receipt,
                                print_archive=False)
        review_hold.request_notice_delivery(PENDING_READER)
        path.unlink(missing_ok=True)


def report_unread_failure(owner: str, previous: str, detail: str, *, expires: float = math.inf) -> None:
    body = f"Cannot recover unread messages for {owner} from session {previous}. {detail}"
    receipt = text_hash(body)
    identity = staff.StaffId(owner.removeprefix(STAFF_PREFIX))
    path, payload = review_hold.release_request([*review_hold.kept_command(identity), "--unread-notice", body, receipt])
    saved = True
    try:
        write_atomic(path, payload, new_file_mode=0o600)
    except OSError as error:
        # The mailbox of the pending reader can still accept the notice.
        saved = False
        report_release_error(path.name, str(error))
    try:
        transfer_unread_notice(path, owner, body, receipt, expires)
    except (*review_hold.BATCH_READ_ERRORS, staff.StaffRefused, SystemExit) as error:
        if not saved:
            raise
        report_release_error(path.name, str(error))
        if expires == math.inf:
            # Staff can request a notice without a running release worker.
            _ = review_hold.start_kept_delivery(PENDING_READER)


def record_unread_failure(warning: Path, detail: str, notify: Callable[[str], None]) -> None:
    """Only a valid counter can delay a notice."""
    receipt = text_hash(detail)
    limit = conf.read("send").value("release_request_attempts", conf.positive_whole, default=3)
    try:
        counts = as_dict(loads(warning.read_text()))
        last = counts.get("last")
        if (not isinstance(last, str) or last == "last" or last not in counts or
                any(not re.fullmatch("[0-9a-f]{64}", key) or type(value) is not int or not 1 <= value <= limit
                    for key, value in counts.items() if key != "last")):
            raise ValueError("Invalid recovery counter")
    except FileNotFoundError:
        counts = {}
    except (OSError, ValueError, RecursionError):
        notify(detail)
        return
    if counts.get("last") != receipt:
        print(f"release request: {warning.with_suffix('.json')}: {detail}", file=sys.stderr)
        counts["last"] = receipt
    count = counts.get(receipt, 0)
    assert isinstance(count, int)
    count = min(count + 1, limit)
    known = [value for value in counts.values() if isinstance(value, int)]
    # An error text can contain a random name. Changing texts share the first notice.
    if limit not in known and sum(known) + 1 >= limit or count == limit and counts.get(receipt) != limit:
        notify(detail)
        count = limit
    counts[receipt] = count
    try:
        write_atomic(warning, json.dumps(counts))
    except OSError:
        if count < limit:
            notify(detail)


def possible_peer_enqueue(line: bytes) -> bool:
    if not re.search(rb'"operation"\s*:\s*"enqueue"', line):
        return False
    content = re.search(rb'"content"\s*:\s*"([^"\r\n]*)', line)
    if not content or b"cross-session-message" in line:
        return True
    return any(prefix.startswith(content[1]) or content[1].startswith(prefix)
               for prefix in (b"<cross-session-message", b"Another Claude session sent a message:"))


POSITION_TAIL_BYTES = 4096


@dataclass(frozen=True)
class TranscriptPosition:
    """The start of a record: its byte offset and the number of lines before it.

    The tail is the end of the line directly before the position. It shows a rewrite of the file in place.
    """
    offset: int = 0
    number: int = 0
    tail_size: int = 0
    tail_hash: str = ""

    @classmethod
    def after(cls, line: bytes, offset: int, number: int) -> TranscriptPosition:
        tail = line[-POSITION_TAIL_BYTES:]
        return cls(offset, number, len(tail), hashlib.sha256(tail).hexdigest())

    def is_current(self, source: Path) -> bool:
        # Nothing rewrites a compressed transcript, and a comparison must decode it.
        if self.offset == 0 or source.suffix == ".zst":
            return True
        with source.open("rb") as stream:
            _ = stream.seek(self.offset - self.tail_size)
            return hashlib.sha256(stream.read(self.tail_size)).hexdigest() == self.tail_hash


def _saved_position(value: object) -> TranscriptPosition:
    saved = as_dict(value)
    offset, number = saved.get("offset"), saved.get("number")
    if type(offset) is not int or offset < 0 or type(number) is not int or number < 0:
        raise ValueError("Invalid transcript position")
    if offset == 0:
        return TranscriptPosition()
    size, digest = saved.get("tail_size"), saved.get("tail_hash")
    if type(size) is not int or not 0 < size <= min(offset, POSITION_TAIL_BYTES) or not isinstance(digest, str):
        raise ValueError("Invalid transcript position")
    return TranscriptPosition(offset, number, size, digest)


class UnreadScanAdvanced(TimeoutError):
    """The scan reached its time limit, and its checkpoint is after the checkpoint of the previous try."""


@dataclass
class UnreadScan:
    # The position at which this try started.
    start: TranscriptPosition = TranscriptPosition()
    enqueued: dict[str, str] = field(default_factory=dict)
    received: list[str] = field(default_factory=list)
    damage: list[str] = field(default_factory=list)
    times: dict[str, str] = field(default_factory=dict)
    # The time of the last record that the scan read.
    at: str = ""
    # The first message record from the restart time or later, if there is one. The new process holds its message.
    late: TranscriptPosition | None = None
    offset: int = field(init=False)
    number: int = field(init=False)
    last_line: bytes = field(init=False, default=b"")

    def __post_init__(self) -> None:
        self.offset, self.number = self.start.offset, self.start.number

    def position(self) -> TranscriptPosition:
        if self.offset == self.start.offset:
            return self.start
        return TranscriptPosition.after(self.last_line, self.offset, self.number)

    def next_start(self) -> TranscriptPosition:
        return self.late or self.position()

    def checkpoint(self) -> dict[str, object]:
        return {**asdict(self.position()), "enqueued": self.enqueued, "received": self.received, "damage": self.damage,
                "times": self.times, "at": self.at, "late": asdict(self.late) if self.late else None}

    def lines(self, source: Path) -> Generator[bytes]:
        stream = (transcripts.transcript_lines(source, offset=self.offset) if self.offset
                  else transcripts.transcript_lines(source))
        complete = True
        for line in stream:
            if not complete:
                # The writer added text after the read. The next scan reads the full record.
                return
            yield line
            complete = line.endswith(b"\n")
            # The writer can still append to an incomplete final record. The next scan reads it again.
            if complete:
                self.number += 1
                self.offset += len(line)
                self.last_line = line
            operation_deadline.check()


@dataclass(frozen=True)
class UnreadSearch:
    messages: list[Message]
    # The key names the transcript file. The next recovery of the previous session starts here.
    next_starts: dict[str, TranscriptPosition]


def unread_peers(previous: str, current: str, owner: str, damage: list[str], checkpoint: Path, *,
                 live: bool = False, restarted: datetime | None = None) -> UnreadSearch:
    """Only evidence for the same message can confirm receipt."""
    scans: dict[str, UnreadScan] = {}
    try:
        saved = as_dict(loads(checkpoint.read_text()))
        for key, data in saved.items():
            record = as_dict(data)
            position = _saved_position(record)
            enqueued = as_dict(record.get("enqueued"))
            received = as_list(record.get("received"))
            damaged = as_list(record.get("damage"))
            times = as_dict(record.get("times"))
            if ("late" not in record or not isinstance(record.get("enqueued"), dict)
                    or not isinstance(record.get("received"), list) or not isinstance(record.get("damage"), list)
                    or not all(isinstance(text, str)
                               for text in (*enqueued.values(), *received, *damaged, *times.values()))):
                raise ValueError("Invalid scan position")
            scans[key] = UnreadScan(position, cast(dict[str, str], enqueued),
                                    cast(list[str], received), cast(list[str], damaged), cast(dict[str, str], times),
                                    as_str(record.get("at")),
                                    None if record["late"] is None else _saved_position(record["late"]))
    except FileNotFoundError:
        pass
    except (ValueError, TypeError):
        scans.clear()
    recovery = saved_recovery(owner, previous)
    try:
        return scan_unread_peers(previous, current, owner, damage, scans, recovery, live=live, restarted=restarted)
    except TimeoutError as error:
        write_atomic(checkpoint, json.dumps({key: scan.checkpoint() for key, scan in scans.items()}),
                     new_file_mode=0o600)
        if any(scan.offset > scan.start.offset for scan in scans.values()):
            raise UnreadScanAdvanced(str(error)) from error
        raise


UNREAD_NOTE = "The previous session did not read this message"


def _with_unread_note(message: Message, at: str) -> Message:
    """An old order must not look new. The Sent line has no date."""
    if message.text.startswith(UNREAD_NOTE):
        return message
    day = ""
    with suppress(ValueError):
        day = f" of {shown_time(datetime.fromisoformat(at), labeled=True)}"
    note = f"{UNREAD_NOTE}{day}. Check that it still applies before you act."
    return replace(message, text=f"{note}\n{message.text}")


def _recovered_until_path(owner: str) -> Path:
    return queue_path(owner).with_suffix(".recovered")


@dataclass(frozen=True)
class SavedRecovery:
    """The last restart of a session whose lost messages are in the mailbox."""
    until: str = ""
    # The key names the transcript file. A file without a position needs a full read.
    starts: dict[str, TranscriptPosition] = field(default_factory=dict)


def saved_recovery(owner: str, session: str) -> SavedRecovery:
    try:
        saved = as_dict(loads(_recovered_until_path(owner).read_text()))
        at = as_str(saved.get("until"))
        if not at or saved.get("session") != session:
            return SavedRecovery()
        starts: dict[str, TranscriptPosition] = {}
        for key, value in as_dict(saved.get("starts")).items():
            with suppress(ValueError):
                starts[key] = _saved_position(value)
        return SavedRecovery(_transcript_time(datetime.fromisoformat(at)), starts)
    except (OSError, ValueError):
        # A new search of the full transcript can only repeat a message.
        return SavedRecovery()


def save_recovered_until(owner: str, session: str, restarted: datetime,
                         starts: dict[str, TranscriptPosition]) -> None:
    until = _transcript_time(restarted)
    if until > saved_recovery(owner, session).until:
        write_atomic(_recovered_until_path(owner), json.dumps({
            "session": session, "until": until, "starts": {key: asdict(start) for key, start in starts.items()}}))


def _transcript_time(at: datetime) -> str:
    return at.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def scan_unread_peers(previous: str, current: str, owner: str, damage: list[str],
                      scans: dict[str, UnreadScan], recovery: SavedRecovery, *, live: bool = False,
                      restarted: datetime | None = None) -> UnreadSearch:
    """Skip messages that an earlier recovery saved, and messages that the process of `restarted` holds."""
    pending: dict[str, Message] = {}
    received: set[str] = set()
    next_starts: dict[str, TranscriptPosition] = {}
    since = recovery.until
    end = _transcript_time(restarted) if restarted else ""
    for session in dict.fromkeys((previous, current)):
        operation_deadline.check()
        sources = unread_sources(session)
        if session == previous and not sources:
            raise MissingPreviousTranscript(f"No transcript for {previous}")
        for source in sources:
            operation_deadline.check()
            info = source.stat()
            key = f"{source}:{info.st_dev}:{info.st_ino}"
            if key not in scans:
                # The records before the start position are older than the saved time.
                scans[key] = UnreadScan(recovery.starts[key], at=since) if key in recovery.starts else UnreadScan()
            scan = scans[key]
            if not scan.start.is_current(source):
                # The file can have lost a record that an earlier try found.
                scan = scans[key] = UnreadScan(enqueued=scan.enqueued, received=scan.received, times=scan.times)
            for line in scan.lines(source):
                if b"cross-session-message" not in line and b'"queue-operation"' not in line:
                    continue
                row = transcripts.transcript_fields(line)
                if row is None:
                    detail = f"{source}:{scan.number + 1}: skipped a damaged transcript record."
                    print(detail, file=sys.stderr)
                    if session == previous and scan.at >= since and possible_peer_enqueue(line):
                        if line.endswith(b"\n"):
                            scan.damage.append(detail)
                        elif not live:
                            # The next scan reads an incomplete final record again.
                            damage.append(detail)
                    continue
                at = scan.at = as_str(row.get("timestamp")) or scan.at
                if end and at >= end and scan.late is None:
                    scan.late = scan.position()
                record = input_record(row)
                if record is None:
                    continue
                form, texts = record
                for text in texts:
                    if form is InputRecord.QUEUED:
                        if (session == previous and at >= since and (not end or at < end)
                                and (message := transcript_peer(text, owner))):
                            scan.enqueued[message.delivery_id] = text
                            scan.times[message.delivery_id] = at
                    elif message := transcript_peer(text, owner):
                        scan.received.append(message.delivery_id)
            if session == previous:
                next_starts[key] = scan.next_start()
            damage.extend(scan.damage)
            received.update(scan.received)
            for tag, item in scan.enqueued.items():
                if message := transcript_peer(item, owner):
                    pending[tag] = _with_unread_note(message, scan.times.get(tag, ""))
        if not pending.keys() - received:
            return UnreadSearch([], next_starts)
    return UnreadSearch([message for tag, message in pending.items() if tag not in received], next_starts)


class InvalidUnreadRequest(ValueError):
    """The request cannot identify a previous session or a remaining mailbox."""


def keep_unread(identity: staff.StaffId, previous: staff.StaffId, damage: list[str], checkpoint: Path, *,
                live: bool = False, restarted: datetime | None = None) -> dict[str, TranscriptPosition]:
    """Return the start positions for the next recovery. The mailbox holds the messages before them."""
    membership = staff.authority_snapshot()
    if membership.completeness is staff.StaffCompleteness.INCOMPLETE:
        raise staff.StaffUnreadable("The staff authority snapshot is incomplete.")
    member = membership.by_id(identity)
    if member is None:
        raise InvalidUnreadRequest(f"Cannot find the current session for {identity}")
    owner = staff_queue_key(identity)
    search = unread_peers(previous, member.current_session, owner, damage, checkpoint, live=live, restarted=restarted)
    if not search.messages:
        return search.next_starts
    path = queue_path(owner)
    delay = conf.read("send").number("session_batch_minutes") * 60
    with locked():
        rows = _read_queue_rows(path)
        saved = {row.message.get("unread_header") for row in rows if isinstance(row, ReadableQueueRow)}
        for message in search.messages:
            header = unread_header(message)
            if header not in saved:
                rows.append(_unread_row(message, owner, header, delay))
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_queue(path, rows)
    _ = review_hold.request_kept_delivery(identity)
    return search.next_starts


def unread_header(message: Message) -> str:
    return f"{message.sent_header} · Delivery ID: {message.delivery_id}"


def _unread_row(message: Message, owner: str, header: str, delay: float) -> ReadableQueueRow:
    at = now()
    entry = _queue_entry(message, "Unread in the previous session.", at)
    entry["stable_recipient"] = owner
    entry["kept_after_busy"] = True
    entry["kept_id"] = uuid.uuid4().hex
    entry["unread_header"] = header
    entry["kept_notice_at"] = at.timestamp() + delay
    return _new_queue_row(entry)


def switched_input_key(message_id: str) -> str:
    return "switched-input:" + message_id


def _switched_message(message_id: str, text: str, owner: str, membership: staff.StaffSnapshot) -> Message:
    """Take the generated header from the queued text. The next delivery writes it again."""
    header = PEER_HEADER.match(text)
    stamp: SenderStamp = UnavailableSender()
    if header:
        with suppress(ValueError):
            stamp = read_sender_stamp(header[2])
    row = _relay_sender_row(stamp, membership)
    native = sender_native_id(stamp)
    sender = (header[3] if header and header[3] else row.name if isinstance(row, staff.StaffRow)
              else "send.py" if native == "unavailable" else native)
    body = header[1] + text[header.end():] if header else text
    return Message(owner, sender, body.partition("\n")[0], body, None, sender, stamp=stamp,
                   sent_header=(header[4] or "") if header else "", delivery_id=text_hash(message_id)[:32],
                   kept_batch_text=True)


def keep_switched_inputs(identity: staff.StaffId, inputs: Iterable[tuple[str, str]]) -> None:
    """Keep each message ID once for the member. The saved key also settles the receipt of the sender."""
    owner = staff_queue_key(identity)
    membership = staff.snapshot()
    path = queue_path(owner)
    delay = conf.read("send").number("session_batch_minutes") * 60
    with locked():
        rows = _read_queue_rows(path)
        saved = {row.message.get("unread_header") for row in rows if isinstance(row, ReadableQueueRow)}
        states = read_key_states(require_readable=True)
        for message_id, text in inputs:
            state = states.setdefault(switched_input_key(message_id), {"last": {}})
            if owner in state["last"]:
                continue
            message = _switched_message(message_id, text, owner, membership)
            header = unread_header(message)
            if header not in saved:
                rows.append(_unread_row(message, owner, header, delay))
            state["last"][owner] = now().isoformat()
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_queue(path, rows)
        write_key_states(states)
    _ = review_hold.request_kept_delivery(identity)


def recover_unread(identity: staff.StaffId, args: list[str], damage: list[str], checkpoint: Path) -> bool:
    """Read once now and once after all processes for the previous session exit."""
    if len(args) < 4:
        raise InvalidUnreadRequest("Missing previous session.")
    try:
        previous = staff.native_id(args[3])
    except staff.StaffRefused as error:
        raise InvalidUnreadRequest(str(error)) from error
    match args[4:]:
        case [host] if host != "--after-exit":
            machine = machine_routes.machine_alias(host)
            if not isinstance(machine, machine_routes.MachineAlias):
                raise InvalidUnreadRequest(machine.reason)
            staff.forward_unread(identity, previous, machine.alias)
            return True
        case ["--damage", str(detail)]:
            damage.append(detail)
            return True
        case ["--restarted", str(at)]:
            try:
                restarted = datetime.fromisoformat(at)
            except ValueError as error:
                raise InvalidUnreadRequest(str(error)) from error
            try:
                starts = keep_unread(identity, previous, damage, checkpoint, live=True, restarted=restarted)
            except MissingPreviousTranscript as error:
                raise InvalidUnreadRequest(str(error)) from error
            # The stopped process can write no more messages.
            save_recovered_until(staff_queue_key(identity), previous, restarted, starts)
            return True
        case ["--after-exit", str(detail)]:
            damage.append(detail)
            liveness = sessions.session_liveness(previous)
        case [] | ["--after-exit"]:
            liveness = sessions.session_liveness(previous)
        case _:
            raise InvalidUnreadRequest("Invalid unread message request.")
    if len(args) > 4 and isinstance(liveness, sessions.SessionLivenessUnknown):
        # The final read cannot start. Count this failure so that its notice goes out.
        raise OSError(liveness.reason)
    ended = isinstance(liveness, sessions.SessionNotLive)
    if ended or len(args) == 4:
        try:
            _ = keep_unread(identity, previous, damage, checkpoint, live=not ended)
        except MissingPreviousTranscript as error:
            if ended:
                if any(next(transcripts.codex_rollouts(home / folder, previous,
                                                            check_deadline=operation_deadline.check), None)
                       for home in transcripts.codex_transcript_homes(check_deadline=operation_deadline.check)
                       for folder in ("sessions", "archived_sessions")):
                    return True
                raise InvalidUnreadRequest(str(error)) from error
    return ended


def drain_release_requests(folder: Path, owner_unit: str = "",
                           retries: dict[staff.StaffId, float] | None = None, *,
                           failed: dict[Path, tuple[int, int]] | None = None,
                           deferred: dict[Path, DeferredRelease] | None = None,
                           expires: float = math.inf,
                           collect_into: ReleaseGroups | None = None) -> set[staff.StaffId]:
    notices: set[staff.StaffId] = set()
    deadlines: dict[str, float] = {}
    interval = review_hold.batch_retry_seconds()
    if deferred is None:
        deferred = {}
    rescan = False

    def defer(path: Path, payload: str) -> None:
        version = restore_release_request(path, payload)
        if version is not None:
            deferred[path] = DeferredRelease(version, time.monotonic() + interval)

    groups: ReleaseGroups = {} if collect_into is None else collect_into

    def dispatch(key: review_hold.BatchRecipientKey, args: list[str], request: Path, info: tuple[int, int]) -> None:
        try:
            try:
                current = request.stat()
            except FileNotFoundError:
                return
            if (current.st_mtime_ns, current.st_ino) != info:
                return
            if args[0] == "deliver-kept" and args[2:3] == ["--unread-notice"]:
                body, receipt = args[3:]
                transfer_unread_notice(request, staff_queue_key(staff.StaffId(key.value)), body, receipt, expires)
                return
            deadline = deadlines.setdefault(key.value, time.monotonic() + interval)
            if time.monotonic() >= deadline:
                deferred[request] = DeferredRelease(info, time.monotonic() + interval)
                return
            if args[0] == "deliver-kept" and args[2:3] == ["--unread"]:
                warning = request.with_suffix(".warning")
                attempt = request.with_suffix(".attempt")
                checkpoint = request.with_suffix(".scan")
                identity = staff.StaffId(key.value)
                previous = args[3] if len(args) > 3 else "unknown"

                def notify(detail: str) -> None:
                    try:
                        report_unread_failure(staff_queue_key(identity), previous, detail, expires=expires)
                    except OSError:
                        # Preserve the error text if the inbox cannot create a new file.
                        write_atomic(attempt, detail, new_file_mode=0o600)
                        raise

                damage: list[str] = []
                # A stop or a failed inbox write leaves the original request and this marker.
                try:
                    interrupted = attempt.read_text()
                except FileNotFoundError:
                    pass
                else:
                    notify(interrupted)
                write_atomic(attempt, "The previous recovery attempt did not record its result.", new_file_mode=0o600)
                try:
                    with recipient_release_budget(min(deadline, expires)):
                        operation_deadline.check()
                        finished = recover_unread(identity, args, damage, checkpoint)
                except InvalidUnreadRequest as error:
                    with suppress(OSError):
                        warning.unlink(missing_ok=True)
                    unreadable_release_request(request, info, OSError(str(error)), deferred, interval,
                                               notify_unread=notify)
                    attempt.unlink(missing_ok=True)
                    return
                except (*review_hold.BATCH_READ_ERRORS, staff.StaffRefused) as error:
                    # A scan that advances is a failure only after the time that a batch can wait.
                    if (not isinstance(error, UnreadScanAdvanced) or time.time() - info[0] / 1e9
                            > conf.read("send").number("session_batch_minutes") * 60):
                        detail = " ".join(str(error).split()) or type(error).__name__
                        record_unread_failure(warning, detail, notify)
                    attempt.unlink()
                else:
                    if damage:
                        notify("\n".join(dict.fromkeys(damage)))
                    checkpoint.unlink(missing_ok=True)
                    attempt.unlink()
                    with suppress(OSError):
                        warning.unlink(missing_ok=True)
                    current = request.stat()
                    if (current.st_mtime_ns, current.st_ino) != info:
                        return
                    if finished:
                        request.unlink()
                        return
                    if args[4:] != ["--after-exit"]:
                        write_atomic(request, json.dumps([*args[:4], "--after-exit"]))
                saved = request.stat()
                deferred[request] = DeferredRelease((saved.st_mtime_ns, saved.st_ino), time.monotonic() + interval)
                return
            request.unlink()
            log_release_wait(key.value, None, f"{args[0]}: {request.name}", None, inbox_ns=info[0])
            try:
                with recipient_release_budget(deadline):
                    if args[0] == "deliver-kept":
                        identity = staff.StaffId(key.value)
                        if not identity.startswith((RELAY_REPLY_PREFIX, POSTMASTER_CHECK)):
                            notices.add(identity)
                        release_kept(identity, retries, ready=len(args) == 2)
                    else:
                        with review_hold.defer_timer_retries(defer):
                            release_inbox_batch(key, args, owner_unit)
            except TimeoutError:
                defer(request, json.dumps(args))
                log_busy_reservations(key, "The recipient reached its release time limit.")
        except (*review_hold.BATCH_READ_ERRORS, staff.StaffRefused, SystemExit) as error:
            if args[0] == "deliver-kept" and args[2:3] in (["--unread"], ["--unread-notice"]):
                deferred[request] = DeferredRelease(info, time.monotonic() + interval)
            elif failed is not None and isinstance(error, OSError):
                failed[request] = info
            report_release_error(request.name, f"release request: {request}: {error}")

    requests = release_requests(folder, failed, deferred)
    for request, info in sorted(requests, key=lambda pair: (0, 0) if isinstance(pair[1], OSError) else pair[1]):
        if isinstance(info, OSError):
            unreadable_release_request(request, None, info, deferred, interval)
            rescan |= request in deferred
            continue
        if (prior := deferred.get(request)) is not None:
            if prior.version == info and prior.deadline > time.monotonic():
                continue
            del deferred[request]
        try:
            try:
                raw = cast(object, json.loads(request.read_text(encoding="utf-8")))
                if not isinstance(raw, list) or not all(isinstance(arg, str) for arg in cast(list[object], raw)):
                    raise ValueError("invalid release request")
                args = cast(list[str], raw)
                if len(args) < 2 or args[0] not in ("deliver-kept", "release-producer-batch"):
                    raise ValueError("invalid release request")
                key = review_hold.BatchRecipientKey(args[1])
            except FileNotFoundError:
                continue
            except OSError as error:
                unreadable_release_request(request, info, error, deferred, interval)
                rescan |= request in deferred
                continue
            except (ValueError, RecursionError) as error:
                rescan = True
                saved = request.rename(request.with_suffix(f".{uuid.uuid4().hex}.invalid"))
                report_release_error(request.name, f"invalid release request saved at {saved}: {error}")
                continue
            task = partial(dispatch, key, args, request, info)
            if args[2:3] == ["--unread-notice"]:
                task()
            else:
                groups.setdefault(release_owner(key), []).append(task)
        except (*review_hold.BATCH_READ_ERRORS, staff.StaffRefused, SystemExit) as error:
            if failed is not None and isinstance(error, OSError):
                failed[request] = info
            report_release_error(request.name, f"release request: {request}: {error}")
    if collect_into is None:
        run_release_groups(groups)
    if rescan:
        # A request can arrive after the first scan. Keep each deferred request for its retry.
        notices.update(release_waiting_batches(retries, respect_deadlines=True, pending=set(deferred),
                                               collect_into=collect_into))
    return notices


def next_kept_notice(notices: dict[staff.StaffId, float], *, until: float = math.inf) -> float | None:
    at = now().timestamp()
    for identity, deadline in tuple(notices.items()):
        if time.monotonic() >= until:
            break
        if deadline > at:
            continue
        try:
            with operation_deadline.within(until), recipient_release_budget():
                member = kept_member(identity)
                due = check_kept_notices(member)
            if due is not None and due <= at and time.monotonic() < until:
                due = at + review_hold.batch_retry_seconds()
            if due is None:
                del notices[identity]
            else:
                notices[identity] = due
        except (OSError, ValueError, staff.StaffRefused) as error:
            report_release_error(identity, f"release notice: {identity}: {error}")
            notices[identity] = at + review_hold.batch_retry_seconds()
    return min(notices.values(), default=None)


RELEASE_WORKER = (sys.executable, str(Path(__file__).resolve()), "release-worker")


def hand_over_release_worker(descriptor: int, *startup: str) -> None:
    """Pass the locked inbox to a fresh worker. The last open descriptor owns the lock."""
    from scripts.lib import process_stop

    parent, child = socket.socketpair()
    with parent, child:
        _ = subprocess.Popen([*process_stop.own_scope_prefix(), *RELEASE_WORKER, "confirm", *startup], stdin=descriptor,
                             stdout=child.fileno(), stderr=subprocess.DEVNULL, start_new_session=True)
        child.close()
        parent.settimeout(5)
        if parent.recv(1) != b"R":
            raise OSError("The successor did not confirm the inbox lock.")
        # A late successor cannot start after the parent has closed the socket.
        parent.sendall(b"G")


def replace_release_worker(descriptor: int, *startup: str) -> None:
    """End this worker. Continue in place if the host cannot create another process."""
    try:
        hand_over_release_worker(descriptor, *startup)
    except OSError as error:
        log_release_wait("release worker", None, str(error), None)
        _ = os.dup2(descriptor, 0)
        os.execv(sys.executable, [*RELEASE_WORKER[:2], *startup] if startup else [*RELEASE_WORKER])


def confirm_release_owner() -> bool:
    """Only the successor that receives permission can start a drain."""
    try:
        with socket.fromfd(1, socket.AF_UNIX, socket.SOCK_STREAM) as channel:
            # Only the parent sets a timeout. Socket closure cancels the handover.
            channel.setblocking(True)
            channel.sendall(b"R")
            return channel.recv(1) == b"G"
    except OSError:
        return False


def run_release_worker(folder: Path, descriptor: int, owner_unit: str = "", *, inherited: bool = False,
                       recovery: dict[staff.StaffId, float] | None = None) -> int:
    """One machine owns this inbox. New requests wake the owner through the pipe."""
    idle_seconds = 2 * review_hold.batch_retry_seconds()
    lifetime = conf.read("send").value("release_worker_max_seconds", conf.positive_whole, default=idle_seconds)
    until = time.monotonic() + lifetime
    pipe = folder / "wake"
    with suppress(FileExistsError):
        os.mkfifo(pipe, 0o600)
    with (os.fdopen(os.open(pipe, os.O_RDWR | os.O_NONBLOCK), "rb", buffering=0) as wake,
          selectors.DefaultSelector() as selector):
        _ = selector.register(wake, selectors.EVENT_READ)
        retries: dict[staff.StaffId, float] = {} if recovery is None else recovery
        failed: dict[Path, tuple[int, int]] = {}
        deferred: dict[Path, DeferredRelease] = {}
        notices: dict[staff.StaffId, float] = {}
        groups: ReleaseGroups = {}
        if not inherited and recovery is None:
            notices = release_waiting_batches(retries, respect_deadlines=True, collect_into=groups)
        updates: list[set[staff.StaffId]] = []
        retired = False

        def retire() -> None:
            # New requests must not wait for the deliveries that still run.
            nonlocal retired
            log_release_wait("release worker", None, "The successor starts. This worker finishes its deliveries.", None)
            try:
                hand_over_release_worker(descriptor)
                retired = True
            except OSError as error:
                log_release_wait("release worker", None, str(error), None)

        def collect() -> ReleaseGroups:
            incoming: ReleaseGroups = {}
            updates.append(drain_release_requests(folder, owner_unit, retries, failed=failed, deferred=deferred,
                                                  expires=until, collect_into=incoming))
            return incoming

        drain = True
        while True:
            if drain:
                deferred = {path: retry for path, retry in deferred.items() if retry.deadline > time.monotonic()}
                for owner, tasks in collect().items():
                    groups.setdefault(owner, []).extend(tasks)
                # A finisher cannot replace itself with a successor process.
                run_release_groups(groups, wake=wake.fileno(), collect=collect, expires=until,
                                   retire=retire if recovery is None else None)
                if retired:
                    for identity in retries:
                        _ = review_hold.start_kept_delivery(identity, timer=True)
                    return 0
                groups = {}
                for update in updates:
                    for identity in update:
                        notices[identity] = 0.0
                updates.clear()
            if inherited and time.monotonic() < until:
                # The previous worker already scanned the mailboxes. Restore only the notice deadlines.
                for identity, deadline in restore_kept_notices().items():
                    _ = notices.setdefault(identity, deadline)
                inherited = False
            if time.monotonic() < until:
                _ = next_kept_notice(notices, until=until)
            for identity, deadline in tuple(retries.items()):
                if time.monotonic() >= until:
                    break
                if review_hold.arm_kept_timer(identity, deadline):
                    del retries[identity]
                    # An earlier delivery timer also checks this mailbox for late notices.
                    if identity in notices and deadline < notices[identity]:
                        del notices[identity]
            due = min((*notices.values(), *retries.values()), default=None)
            remaining = until - time.monotonic()
            if remaining <= 0 and not retries and due is not None and due > now().timestamp():
                # The next notice can precede every delivery timer.
                if review_hold.arm_kept_timer(min(notices, key=notices.__getitem__), due):
                    due = None
            if recovery is not None and remaining <= 0:
                # A finisher cannot replace itself with a successor process.
                until = time.monotonic() + lifetime
                drain = True
                continue
            if remaining <= 0:
                reason = "The worker reached its lifetime."
                if retries:
                    reason = "The successor will schedule the delivery retries."
                elif due is not None or inherited:
                    reason = "The successor will check the notice deadlines."
                log_release_wait("release worker", None, reason, due or None)
                if due is not None or inherited or deferred:
                    # The successor reads the saved retry times even without a working timer service.
                    for identity in retries:
                        path, payload = review_hold.release_request([*review_hold.kept_command(identity), "timer"])
                        write_atomic(path, payload)
                    replace_release_worker(descriptor)
                    return 0
            else:
                timeout = idle_seconds if due is None else max(0.0, due - now().timestamp())
                if deferred:
                    timeout = min(timeout, max(0.0, min(retry.deadline for retry in deferred.values()) - time.monotonic()))
                if recovery is not None and due is None and not deferred:
                    timeout = 0
                if selector.select(min(timeout, remaining)):
                    _ = os.read(wake.fileno(), 65536)
                    drain = time.monotonic() < until
                    continue
            if due is not None or deferred:
                for identity, deadline in tuple(retries.items()):
                    if time.monotonic() >= until:
                        break
                    if deadline <= now().timestamp():
                        release_kept(identity, retries)
                drain = time.monotonic() < until
                continue
            # A request that arrived just before the unlock saw a busy owner.
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            if not any(release_requests(folder, failed)):
                return 0
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
            drain = True
            if time.monotonic() >= until:
                if recovery is not None:
                    until = time.monotonic() + lifetime
                    continue
                if remaining > 0:
                    log_release_wait("release worker", None, "The worker reached its lifetime.", None)
                replace_release_worker(descriptor)
                return 0


def accepted_and_parked(entry: QueuedMessage) -> bool:
    """No director copy is due, and only a turn of the worker can still read this copy."""
    return (entry["reason"] == RUN_RESULT and entry.get("director_delivery") == "confirmed"
            and not entry.get("duty_due") and not active_kept(entry))


def can_end_by_notice(entry: QueuedMessage) -> bool:
    """The saved director did not accept this result, so a delivered notice can end it. A stopped pass gets no notice."""
    return (entry["reason"] == RUN_RESULT and entry.get("director_delivery") == "pending" and "director_id" in entry
            and not entry.get("after_stop"))


def result_notice_delivered(entry: QueuedMessage, states: KeyStates) -> bool:
    """Tell if a delivery recorded that a reader received the notice of this result."""
    return any("notice_delivered" in states.get(f"missing-recipient:{role}:{kept_attempt_key(entry)}", {"last": {}})
               for role in ("owner", "alternate"))


def remove_results_without_readers(paths: set[Path]) -> None:
    """Remove a result after its worker left the staff, if its director or a reader of its notice received the text."""
    if not paths:
        return
    try:
        membership = staff.authority_snapshot()
    except (OSError, ValueError, staff.StaffRefused):
        return
    if membership.completeness is not staff.StaffCompleteness.COMPLETE:
        return
    # A member with an open retirement can still return.
    present = {row.id for row in membership.all_rows} | {*membership.pending_retire, *membership.retirement_cleanup}

    @cache
    def notice_states() -> KeyStates:
        """Read the keys one time for all results. Only a manual reopen removes a delivery mark."""
        try:
            return read_key_states(require_readable=True)
        except (OSError, ValueError) as error:
            report_release_error("result notices", f"The message keys are unreadable. No notice counts as delivered. {error}")
            return {}

    def reader_left(entry: QueuedMessage) -> bool:
        owner = _saved_mailbox_key(entry)
        return owner.startswith(STAFF_PREFIX) and staff.StaffId(owner.removeprefix(STAFF_PREFIX)) not in present

    for path in sorted(paths):
        try:
            with locked():
                remaining: list[QueueRow] = []
                removed: list[tuple[QueuedMessage, str]] = []
                changed = False
                for row in result_rows_locked(path):
                    if isinstance(row, ReadableQueueRow):
                        entry = row.message
                        worker_left = reader_left(entry)
                        if worker_left and accepted_and_parked(entry):
                            removed.append((entry, "No director copy is due. The worker left the staff."))
                            continue
                        if can_end_by_notice(entry):
                            no_reader = (worker_left and entry.get("director_id") not in present
                                         and not queued_result_transport(entry))
                            if no_reader and result_notice_delivered(entry, notice_states()):
                                removed.append((entry, "A reader received the notice with the result. "
                                                + "The worker and the director left the staff."))
                                continue
                            prior = entry.copy()
                            _ = entry.pop("tries_stopped", None)
                            if no_reader and "duty_due" not in entry:
                                # The next try requests the notice.
                                entry["duty_due"] = True
                            elif no_reader and not entry.get("duty_due"):
                                # The notice was requested. The result stays, but no try can find a reader.
                                entry["tries_stopped"] = True
                                _ = entry.pop("kept_after_busy", None)
                            if entry != prior:
                                row = _new_queue_row(entry)
                                changed = True
                    remaining.append(row)
                if not removed and not changed:
                    continue
                _rewrite_queue(path, remaining)
                _forget_kept_receipts_locked([receipt for entry, _ in removed
                                              for receipt in (entry.get("kept_receipt", ""), kept_attempt_key(entry)) if receipt])
                for entry, detail in removed:
                    log_kept_locked(entry, "removed", detail, parked=True)
        except (OSError, ValueError) as error:
            report_release_error(path.name, f"retained result removal: {path}: {error}")


def check_result_timers() -> None:
    """Wake each unfinished result mailbox without changing its retry deadline."""
    results: set[staff.StaffId] = set()
    retained: set[Path] = set()
    _ = restore_kept_notices(result_mailboxes=results, retained_results=retained)
    for identity in sorted(results):
        try:
            if not review_hold.start_kept_delivery(identity, timer=True):
                report_release_error(identity, f"{identity}: wake failed; result remains queued")
        except OSError as error:
            report_release_error(identity, f"{identity}: wake failed; result remains queued. {error}")
    # The removal can wait for a lock or for the other machine. No wake waits for it.
    remove_results_without_readers(retained)


def check_reply_timers() -> None:
    at = now()
    for folder in ("unresolved-replies", "socket-reply-queues"):
        for marker in (STATE / folder).glob("*.jsonl"):
            path = STATE / "queue" / marker.name if folder == "socket-reply-queues" else marker
            try:
                rows = _read_queue_rows(path, claims_needed=False)
            except (OSError, ValueError):
                continue
            for row in rows:
                if not isinstance(row, ReadableQueueRow):
                    continue
                entry = row.message
                if folder == "socket-reply-queues":
                    if not entry.get("socket_reply") or not active_kept(entry):
                        continue
                    owner = _saved_mailbox_key(entry)
                    if not owner.startswith((STAFF_PREFIX, SESSION_PREFIX, CODEX_PREFIX)):
                        continue
                    identity = staff.StaffId(owner.removeprefix(STAFF_PREFIX))
                else:
                    owner = ""
                    identity = staff.StaffId(RELAY_REPLY_PREFIX + path.stem)
                try:
                    start = datetime.fromisoformat(entry["time"])
                    retry = review_hold.kept_marker(identity).with_suffix(".retry")
                    if retry.exists():
                        deadline, delay = map(float, retry.read_text().split())
                    else:
                        deadline, delay = start.timestamp() + 60, 60.0
                    if owner:
                        deadline = mailbox_wake(owner, at.timestamp(), deadline, delay)
                    if (at < start + timedelta(minutes=15) and deadline > at.timestamp()
                            and review_hold.kept_timer_active(identity, deadline)):
                        continue
                except (OSError, ValueError, IndexError):
                    pass
                _ = review_hold.start_kept_delivery(identity, timer=True)
                return


def release_entry(argv: list[str]) -> int:
    if argv in (["check-reply-timers"], ["check-reply-timers", "--results-only"]):
        check_result_timers()
        if len(argv) == 1:
            check_reply_timers()
        return 0
    if argv[:1] == ["release-worker"] or argv[:1] in (["deliver-kept"], ["release-producer-batch"]):
        folder = review_hold.release_inbox()
        lock = folder / "owner"
        if lock.exists() and os.path.samestat(os.fstat(0), lock.stat()):
            fcntl.flock(0, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if argv[0] == "release-worker":
                if argv[1:2] == ["start"]:
                    replace_release_worker(0, *argv[2:])
                    return 0
                if argv[1:2] == ["confirm"] and not confirm_release_owner():
                    return 1
                if not argv[2:]:
                    return run_release_worker(folder, 0, inherited=True)
                argv = argv[2:]
            return run_release_worker(folder, 0, argv[2] if len(argv) == 3 else "")
        if len(argv) == 3 and argv[0] == "release-producer-batch":
            key = review_hold.BatchRecipientKey(argv[1])
            if review_hold.matches_producer_timer(key, argv[2]):
                review_hold.enqueue_old_timer(key, argv[2])
                return 0
    return main(argv)


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "scheduled-target":
        reference = argv[1].removeprefix(SESSION_PREFIX).removeprefix(STAFF_PREFIX)
        try:
            membership = staff.initial_snapshot()
            row = membership.by_member_reference(reference)
            if row is not None and is_test_kind(row.kind) and isinstance(row.ownership, staff.RecordedOwnership):
                print(f"{staff_queue_key(row.id)} {row.ownership.generation}")
        except (OSError, ValueError, staff.StaffRefused) as error:
            print(error, file=sys.stderr)
            return EXIT["failed"]
        return 0
    if marker := os.environ.get("TEST_SENDER_GUARD"):
        _ = Path(marker).write_text("real sender refused\n")
        print("REFUSED: real scripts/message/send.py is forbidden in tests", file=sys.stderr)
        return 1
    user_target = f"--to={USER}" in argv or any(left == "--to" and right == USER for left, right in zip(argv, argv[1:]))
    has_template = "--text-id" in argv or any(value.startswith("--text-id=") and value != "--text-id=" for value in argv)
    if user_target and not has_template and argv[:1] != ["retire"]:
        print("REFUSED: " + push_texts.TEMPLATE_REQUIRED)
        return EXIT["refused"]
    match argv:
        case ["receive-parked"]:
            return receive_parked_message(sys.stdin.read())
        case ["question-push-drain"]:
            return question_pushes.drain()
        case ["question-push-release"]:
            return silence.end_if_past()
        case ["question-push-clear", sender, key, encoded, *flags] if flags in ([], ["--emergency"]):
            try:
                reference = push_reference.read_reference(cast(object, json.loads(encoded)))
            except (OSError, ValueError) as error:
                print(error, file=sys.stderr)
            else:
                if reference["kind"] == "question":
                    code, line = retire_recorded_question(PushIdentity(sender, key, reference), emergency=bool(flags))
                    print(line, file=sys.stderr if code else sys.stdout)
                    return code
            return EXIT["failed"]
        case ["release-producer-batch", identity] | ["release-producer-batch", identity, _] | [
            "release-producer-batch", identity, "--previous-session", _
        ]:
            try:
                key = review_hold.BatchRecipientKey(identity)
                previous = argv[3] if len(argv) == 4 else ""
                result = (release_batch_from_timer(key, argv[2]) if len(argv) == 3
                          else release_producer_batch(key, previous_session=previous))
                if len(argv) == 3 and isinstance(result, DirectorBatchLockBusy):
                    log_busy_reservations(key, result.detail)
            except review_hold.DirectorReleaseLockBusy as error:
                result = DirectorBatchLockBusy("kept", str(error))
            except (*review_hold.BATCH_READ_ERRORS, staff.StaffRefused) as error:
                result = batch_release_failure(identity, f"producer batch: {error}")
            print(f"{result.outcome.upper()}: {result.detail}")
            return EXIT[result.outcome]
        case ["release-director-batch", session, "--under-lock", identity] | ["release-under-lock", identity, session]:
            review_hold.release_under_lock(staff.StaffId(identity), session, sys.stdin.fileno())
            return 0
        case ["release-director-batch", session]:
            result = release_due_director_batches(session)
            print(f"{result.outcome.upper()}: {result.detail}")
            return EXIT[result.outcome]
        case ["release-legacy-review", session] | ["release-legacy-review", session, "--previous-session", _]:
            try:
                try:
                    membership = staff.local_snapshot()
                except staff.StaffAbsent:
                    membership = staff.StaffSnapshot(())
                previous = argv[3] if len(argv) == 4 else ""
                result = release_legacy_review(session, membership, previous_session=previous)
            except (*review_hold.BATCH_READ_ERRORS, staff.StaffRefused) as error:
                result = batch_release_failure(session, f"saved review messages: {error}",
                                               previous_session=argv[3] if len(argv) == 4 else "")
            print(f"{result.outcome.upper()}: {result.detail}")
            return EXIT[result.outcome]
        case ["repeat-notices"]:
            repeat_guard.drain(Path(os.environ.get("SEND_REPEAT_STATE", str(STATE / "repeats"))), attempt_repeat_notice, now().timestamp(),
                               cleanup_seconds=2 * kill_grace())
        case ["repeat-notice-attempt"]:
            request = as_dict(loads(sys.stdin.read()))
            state = repeat_guard.decode(json.dumps(request["state"]))
            notice = next(item for item in state.notices if (item.id, item.kind) == (request["id"], request["kind"]))
            limits = repeat_guard.Limits(**cast(dict[str, int], request["limits"]))
            print(deliver_repeat_notice(state, notice, limits))
        case ["template-fix", failure_json]:
            template_fix_notice(as_dict(loads(failure_json)))
        case ["template-fix-deliver", text_id, text] | ["template-fix-deliver", text_id, _, text]:
            deliver_template_fix(text_id, text)
        case ["retire", *arguments]:
            request = parse_retire(arguments)
            if request.to == USER:
                code, lines = retire_user(request.identity)
                print("\n".join(lines))
                return code
            removed = _retire_queue(request.to, request.identity)
            print(f"retired {removed} queued message{'s' if removed != 1 else ''}")
        case ["clear-check"]:
            code, lines = clear_check()
            if lines:
                print("\n".join(lines))
            return code
        case ["deliver-kept", identity]:
            try:
                result = deliver_kept(staff.StaffId(identity))
                return result.exit_code if isinstance(result, KeptBatchRetry) else result
            except (OSError, ValueError, staff.StaffRefused) as error:
                print(f"send.py: deliver-kept: {error}", file=sys.stderr)
                return EXIT["failed"]
        case ["drain-sockets"]:
            try:
                code, lines = drain_socket_queues()
            except (OSError, UnicodeError) as error:
                print(f"send.py: socket drain failed: {error}", file=sys.stderr)
                return EXIT["failed"]
            if lines:
                print("\n".join(lines))
            return code
        case ["ack", key]:
            print(acknowledge(key))
        case ["reopen", key]:
            print(reopen(key))
        case ["review-handoff", key, recipient, staff_id, session]:
            try:
                handoff = review_handoff(key, recipient, staff_id, session)
                wait = result_wait(handoff)
            except (OSError, ValueError) as error:
                print(f"PENDING: Could not read the saved handoff: {error}")
                return EXIT["pending"]
            print(f"SKIPPED: {REVIEW_HANDOFF_READ}")
            if wait is not None:
                print(HANDOFF_HEADER + wait)
            if handoff.not_arrived:
                print(NOT_ARRIVED_HEADER + handoff.not_arrived)
            return EXIT["skipped"]
        case ["once-receipt", key]:
            files = review_hold.PauseFiles.for_key(key)
            try:
                accepted = recover_once(key) if files is None else review_hold.continuation_accepted(key, STATE)
                # Read the relay status even when a follow-up is pending: the read records a confirmed pause relay.
                accepted = accepted or isinstance(
                    once_relay_status(key, require_readable=files is not None, receipt_query=True), RepeatAccepted)
                if accepted and (files is None or key != files.continuation_key
                                 or not current_pause_followup_pending(files)):
                    print(f"SKIPPED: {ONCE_ACCEPTED}")
                    return EXIT["skipped"]
            except (OSError, ValueError) as error:
                print(f"PENDING: could not read the acceptance receipt: {error}")
                return EXIT["pending"]
            print("PENDING: no durable acceptance receipt")
            return EXIT["pending"]
        case ["pending", *named] if len(named) <= 1:
            try:
                _ = pending(named[0] if named else None, emit=True)
            except ValueError as error:
                usage_error(str(error))
        case ["received", sender, at]:
            return print_received(sender, at)
        case ["ack" | "reopen" | "pending" | "received" | "clear-check" | "drain-sockets", *_]:
            usage_error(f"usage: send.py {argv[0]}" + {"pending": " [NAME]", "received": " NAME HH:MM", "clear-check": "",
                         "drain-sockets": ""}.get(argv[0], " KEY"))
        case _:
            options = parse(argv)
            if options.to == USER and os.environ.get(PROBE_ENV) == "1":
                print("not sent: probe sessions never push to the phone")
                return 0
            # The host that delivers the push asks; a --machine forward asks again there with --here.
            if (options.to == USER and options.text_id == MAC_LOCKED_TEXT
                    and not isinstance(options.scope, NamedMachine)):
                from scripts.mac_test import mac_test
                if mac_test.machine_switched_off("mac"):
                    print("SKIPPED: the Mac is off on purpose (enabled.mac=off)")
                    return EXIT["skipped"]
                if options.clears_when:
                    options = options._replace(clears_when=mac_locked_check(options.clears_when))
            result = send(options)
            if (options.forwarded_kept or options.peer_receipt and not options.review_delivery) and isinstance(
                    result, (UncertainRelayDelivery, WorkerMessageUnconfirmed)):
                print("KEPT_COPY_SUBMITTED", file=sys.stderr)
            elif options.forwarded_kept:
                if isinstance(result, DeliveryLimitReached):
                    print("KEPT_COPY_LIMIT", file=sys.stderr)
                elif isinstance(result, (KeptLookupMiss, RecipientNotReached)) and bounded_socket_fault(result.detail):
                    marker = "KEPT_SOCKET_MISSING" if "no messaging socket" in result.detail else "KEPT_SOCKET_DENIED"
                    print(marker, file=sys.stderr)
                elif isinstance(result, KeptLookupMiss):
                    print("KEPT_LOOKUP_MISS", file=sys.stderr)
                elif isinstance(result, KeptRecipientOffline):
                    print("KEPT_SESSION_OFFLINE", file=sys.stderr)
            outcome = ("pending" if options.review_delivery and isinstance(result, UncertainRelayDelivery)
                       else result.outcome)
            if outcome in ("sent", "skipped") and (
                    options.peer_receipt or options.report_recipient or options.broadcast_notice or options.delivery_id
                    or options.message_kind is review_hold.SessionMessageKind.USER_ANNOUNCEMENT):
                print(codex_daemon.ARRIVAL_REPORT + json.dumps(codex_daemon.encode_arrival(result.arrival)), file=sys.stderr)
            print(f"{outcome.upper()}: {result.detail}")
            if (isinstance(result, (PauseHandoff, BatchHandoff, QueuedHandoff))
                    and (options.review_delivery or isinstance(options.result_context, dict) or result.detail == ONE_COPY_WAITS)):
                print(HANDOFF_HEADER + result.wait)
            if options.review_delivery and result.not_arrived:
                print(NOT_ARRIVED_HEADER + result.not_arrived)
            if options.report_recipient and isinstance(result, RepeatGuardHeld):
                print(REPEAT_GUARD_REPORT, file=sys.stderr)
            if outcome == "failed" and options.to.startswith("uds:"):
                print(f"send.py: {result.detail}", file=sys.stderr)
            if isinstance(result.failure, FailedPush):
                failed = result.failure
                record: FailedPushTransportRecord = {"title": failed.title,
                    "action": failed.action.text if isinstance(failed.action, ActionRequired) else None,
                    "body": failed.body, "reviewed": failed.reviewed, "need": failed.need, "held": failed.held,
                    "text_id": failed.text_id, "sender": failed.sender}
                if isinstance(failed.hold, HeldRevision):
                    record["held_source"] = failed.hold.source
                    record["held_identity"] = failed.hold.identity
                print("send.py: failed push JSON: " + json.dumps(record), file=sys.stderr)
            return EXIT[outcome]
    return 0


# A sender holds the conversation lock during this release.
review_hold.release_marked_group = partial(release_director_batch, wait_for_message_state=False)
review_hold.release_clock = lambda: now()
review_hold.release_log_directory = lambda: STATE


if __name__ == "__main__":
    sys.exit(release_entry(sys.argv[1:]))
