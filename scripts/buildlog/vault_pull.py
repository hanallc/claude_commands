"""Sync the Mac vault through natedev and file one question for each outage."""

from __future__ import annotations

import json
import math
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, cast, get_args

from scripts.buildlog import ci
from scripts.buildlog.health import Machine
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib import file_lock, land_main, main_push_lock
from scripts.lib.process_failure import failure_detail
from scripts.lib.user_zone import shown_time
from scripts.buildlog import store
from scripts.buildlog import sync
from scripts.lib import conf
from scripts.message import session_send
from scripts.production import showrunners, staff

STATE_NAME = "vault_pull.json"
LOCAL_VAULT = Path("/home/natepiano/rust/hanadocs")
REGISTRATION = Path.home() / ".claude/scripts/production/update_registration.py"
SEND = Path.home() / ".claude/scripts/message/send.py"
# send.py exit 0 is SENT, SKIPPED or KEPT; exit 1 is QUEUED for a recipient that is not running.
SEND_ACCEPTED = frozenset((0, 1))
UNREACHABLE_GRACE_S = 24 * 60 * 60
COMMAND_TIMEOUT_S = 120
ORIGIN_MAIN = "refs/remotes/origin/main"
MAC_MAIN = "refs/remotes/mac/main"


@dataclass(frozen=True)
class Pulled:
    commits: int


@dataclass(frozen=True)
class Current:
    pass


@dataclass(frozen=True)
class MacMerged:
    commits: int


@dataclass(frozen=True)
class DeferredSync:
    reason: str


@dataclass(frozen=True)
class VaultConflict:
    files: tuple[str, ...]


@dataclass(frozen=True)
class NotOnMain:
    pass


@dataclass(frozen=True)
class MacUnreachable:
    pass


@dataclass(frozen=True)
class IndexLockIdentity:
    """The device, inode and birth time of the Mac index lock."""

    value: str


@dataclass(frozen=True)
class UnidentifiedIndexLock:
    """The remote command could not identify the lock file."""


@dataclass(frozen=True)
class VaultLocked:
    detail: str
    identity: IndexLockIdentity | UnidentifiedIndexLock = UnidentifiedIndexLock()


@dataclass(frozen=True)
class VaultCommandFailed:
    detail: str
    machine: Machine = Machine.NATEDEV


PullStop = VaultConflict | NotOnMain | MacUnreachable | VaultLocked | VaultCommandFailed
PullOutcome = Pulled | Current | DeferredSync | PullStop
StopCause = Literal["conflict", "not_on_main", "mac_unreachable", "vault_locked", "command_failed"]
STOP_CAUSES = frozenset(cast(tuple[StopCause, ...], get_args(StopCause)))


@dataclass(frozen=True)
class LastGoodPull:
    at: float


@dataclass(frozen=True)
class NeverPulled:
    pass


@dataclass(frozen=True)
class ObservedIndexLock:
    identity: IndexLockIdentity | UnidentifiedIndexLock
    first_seen: float


@dataclass(frozen=True)
class NoIndexLockObservation:
    """The outage has no current lock observation."""


@dataclass(frozen=True)
class OpenOutage:
    cause: StopCause
    since: float
    asked: bool
    detail: str
    index_lock: ObservedIndexLock | NoIndexLockObservation = NoIndexLockObservation()
    title: str | None = None
    """The title of the asked question. The title shows a time in the user zone, so a zone change cannot change it."""


@dataclass(frozen=True)
class NoOutage:
    pass


@dataclass(frozen=True)
class VaultState:
    last_good: LastGoodPull | NeverPulled
    outage: OpenOutage | NoOutage


# Mac login can hide the exit status. The printed marker gives the outcome.
# Both machines set merge.ff=only; the merge's --ff fast-forwards when it can, else it makes a merge commit.
REMOTE_PULL = """export LC_ALL=C
outcome() { printf 'VAULT_OUTCOME=%s\\n' "$1"; exit 0; }
g() { git -C rust/hanadocs "$@"; }
report_index_lock() {
  index_path=$(g rev-parse --path-format=absolute --git-path index 2>/dev/null) || return
  identity=$(stat -f '%d:%i:%FB' "$index_path.lock" 2>/dev/null) ||
    identity=$(stat -c '%d:%i:%W' "$index_path.lock" 2>/dev/null) || return
  printf 'VAULT_INDEX_LOCK=%s\\n' "$identity"
}
retry_git() {
  retries_left=${vault_lock_retries:-0}
  while :; do
    output=$(g "$@" 2>&1)
    result=$?
    [ "$result" != 0 ] || return 0
    case "$output" in
      *"index.lock"*"File exists"*|*"File exists"*"index.lock"*)
        if [ "$retries_left" -le 0 ]; then
          printf '%s\\n' "$output" >&2
          report_index_lock
          outcome locked
        fi
        retries_left=$((retries_left - 1))
        sleep "$vault_lock_retry_delay_s" || outcome failed
        ;;
      *) printf '%s\\n' "$output" >&2; return "$result" ;;
    esac
  done
}
branch=$(g symbolic-ref --quiet --short HEAD) || outcome branch
[ "$branch" = main ] || outcome branch
if g rev-parse -q --verify MERGE_HEAD >/dev/null; then
  files=$(g diff --name-only --diff-filter=U) || outcome failed
  if [ -z "$files" ]; then
    files=$(g diff --name-only HEAD) || outcome failed
  fi
  printf '%s\\n' "$files" | sed 's/^/VAULT_CONFLICT=/'
  outcome conflict
fi
retry_git add -A || outcome failed
g diff --cached --quiet
case $? in
  0) ;;
  1) retry_git commit -m 'vault: Mac edits' || outcome failed ;;
  *) outcome failed ;;
esac
count=$(g rev-list --count HEAD..refs/remotes/origin/main) || outcome failed
# A conflict found here leaves no half merge in the work tree, so it needs no abort.
tree=$(g merge-tree --write-tree --name-only --no-messages HEAD refs/remotes/origin/main)
case $? in
  0) ;;
  1) printf '%s\\n' "$tree" | sed '1d;/^$/d;s/^/VAULT_CONFLICT=/'; outcome conflict ;;
  *) outcome failed ;;
esac
if ! retry_git merge --ff --no-edit --no-overwrite-ignore refs/remotes/origin/main; then
  files=$(g diff --name-only --diff-filter=U) || outcome failed
  [ -n "$files" ] || outcome failed
  retry_git merge --abort || outcome failed
  printf '%s\\n' "$files" | sed 's/^/VAULT_CONFLICT=/'
  outcome conflict
fi
commit=$(g rev-parse HEAD) || outcome failed
outcome "merged:$count:$commit"
"""


def run(args: list[str], timeout: float) -> subprocess.CompletedProcess[str] | None:
    """Use the shared transport boundary for every external command."""
    return sync.run(args, timeout)


def git(*args: str) -> subprocess.CompletedProcess[str] | VaultCommandFailed:
    result = run(["git", "-C", str(LOCAL_VAULT), *args], COMMAND_TIMEOUT_S)
    if result is None:
        return VaultCommandFailed("natedev git command did not complete")
    return result


def command_failure(result: subprocess.CompletedProcess[str], machine: Machine = Machine.NATEDEV) -> VaultCommandFailed:
    return VaultCommandFailed(failure_detail(result), machine)


def git_ok(*args: str) -> subprocess.CompletedProcess[str] | VaultCommandFailed:
    result = git(*args)
    if isinstance(result, VaultCommandFailed):
        return result
    return command_failure(result) if result.returncode != 0 else result


def mac_git(*args: str) -> subprocess.CompletedProcess[str] | VaultCommandFailed | MacUnreachable:
    transport = ["-c", "core.sshCommand=" + shlex.join(["ssh", *sync.ssh_options(sync.peer_name())])]
    result = git(*transport, *args)
    if isinstance(result, VaultCommandFailed):
        return MacUnreachable()
    if result.returncode == 0:
        return result
    if result.returncode == 255 or any(text in result.stderr.lower() for text in (
        "connection timed out", "connection refused", "could not resolve hostname",
        "no route to host", "network is unreachable", "connection closed", "permission denied (publickey",
    )):
        return MacUnreachable()
    return command_failure(result, failing_machine())


def failing_machine() -> Machine:
    """A transfer with the Mac also fails on a damaged natedev object, so check natedev first."""
    check = git("fsck", "--connectivity-only", "--no-dangling")
    if isinstance(check, VaultCommandFailed) or check.returncode != 0:
        return Machine.NATEDEV
    return Machine.MAC


def marked(stdout: str, prefix: str) -> tuple[str, ...]:
    return tuple(line.removeprefix(prefix) for line in stdout.splitlines() if line.startswith(prefix))


def index_lock_identity(value: object) -> IndexLockIdentity | UnidentifiedIndexLock:
    if isinstance(value, str) and re.fullmatch(r"[0-9]+:[0-9]+:[1-9][0-9]*(?:\.[0-9]+)?", value):
        return IndexLockIdentity(value)
    return UnidentifiedIndexLock()


def remote_outcome(result: subprocess.CompletedProcess[str]) -> MacMerged | PullStop:
    markers = marked(result.stdout, "VAULT_OUTCOME=")
    if len(markers) == 1:
        value = markers[0]
        if value == "branch":
            return NotOnMain()
        if value == "locked":
            identities = marked(result.stdout, "VAULT_INDEX_LOCK=")
            identity = index_lock_identity(identities[0]) if len(identities) == 1 else UnidentifiedIndexLock()
            return VaultLocked(result.stderr.strip(), identity)
        if value == "conflict":
            return VaultConflict(marked(result.stdout, "VAULT_CONFLICT="))
        merged = re.fullmatch(r"merged:([0-9]+):([0-9a-f]{40}|[0-9a-f]{64})", value)
        if merged:
            return MacMerged(int(merged[1]))
    elif not markers and result.returncode == 255:
        return MacUnreachable()
    return command_failure(result, Machine.MAC)


def publish_mac(merged: MacMerged) -> PullOutcome:
    try:
        with main_push_lock.main_push_lock(LOCAL_VAULT, "vault-pull", wait=False):
            return _publish_mac(merged)
    except BlockingIOError:
        return DeferredSync("the vault lock is busy; the next hour retries")
    except OSError as error:
        return VaultCommandFailed(str(error))


def _publish_mac(merged: MacMerged) -> PullOutcome:
    fetched = mac_git("fetch", f"{sync.peer_name()}:rust/hanadocs", f"refs/heads/main:{MAC_MAIN}")
    if isinstance(fetched, (VaultCommandFailed, MacUnreachable)):
        return fetched
    if not ci.warm():
        return DeferredSync("GitHub credentials are cold; the next hour retries")
    fetched = git_ok("fetch", "origin", "main")
    if isinstance(fetched, VaultCommandFailed):
        return fetched
    contained = git("merge-base", "--is-ancestor", MAC_MAIN, ORIGIN_MAIN)
    if isinstance(contained, VaultCommandFailed):
        return contained
    if contained.returncode == 0:
        return Pulled(merged.commits) if merged.commits else Current()
    if contained.returncode != 1:
        return command_failure(contained)
    forward = git("merge-base", "--is-ancestor", ORIGIN_MAIN, MAC_MAIN)
    if isinstance(forward, VaultCommandFailed):
        return forward
    target = MAC_MAIN
    if forward.returncode == 1:
        tree = git("merge-tree", "--write-tree", "--name-only", "-z", ORIGIN_MAIN, target)
        if isinstance(tree, VaultCommandFailed):
            return tree
        if tree.returncode == 1:
            return DeferredSync("GitHub main conflicts with the Mac; the next hour merges it on the Mac")
        if tree.returncode != 0:
            return command_failure(tree)
        commit = git_ok("commit-tree", tree.stdout.split("\0", 1)[0].strip(),
                        "-p", ORIGIN_MAIN, "-p", target, "-m", "vault: merge Mac edits")
        if isinstance(commit, VaultCommandFailed):
            return commit
        target = commit.stdout.strip()
    elif forward.returncode != 0:
        return command_failure(forward)
    try:
        landed = land_main.land(LOCAL_VAULT, target, "main",
                                time_limit=land_main.CommandTimeLimit(COMMAND_TIMEOUT_S))
    except land_main.NotFastForward:
        return DeferredSync("GitHub main changed; the next hour retries")
    except land_main.LandError as error:
        return VaultCommandFailed(str(error))
    if isinstance(landed.hook, land_main.HookFailed):
        print(land_main.hook_report(landed.hook), file=sys.stderr)
    return Pulled(merged.commits)


def pull() -> PullOutcome:
    peer = sync.peer_name()
    pushed = mac_git("push", f"{peer}:rust/hanadocs", f"{ORIGIN_MAIN}:{ORIGIN_MAIN}")
    if isinstance(pushed, (VaultCommandFailed, MacUnreachable)):
        return pushed
    settings = conf.read("build_targets")
    remote = (f"vault_lock_retries={settings.whole('vault.lock_retries')}\n"
              + f"vault_lock_retry_delay_s={settings.number('vault.lock_retry_delay_s')}\n" + REMOTE_PULL)
    result = run(["ssh", *sync.ssh_options(peer), peer, remote], COMMAND_TIMEOUT_S)
    if result is None:
        return MacUnreachable()
    outcome = remote_outcome(result)
    return publish_mac(outcome) if isinstance(outcome, MacMerged) else outcome


def state_path() -> Path:
    return store.root() / STATE_NAME


@dataclass(frozen=True)
class NoSavedTimestamp:
    """The saved value has no valid time."""


def timestamp(value: object) -> float | NoSavedTimestamp:
    if isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
        return float(value)
    return NoSavedTimestamp()


def read_index_lock(value: object) -> ObservedIndexLock | NoIndexLockObservation:
    if isinstance(value, dict):
        fields = cast(dict[str, object], value)
        first_seen = timestamp(fields.get("first_seen"))
        if isinstance(first_seen, float) and "identity" in fields:
            raw_identity = fields["identity"]
            identity = index_lock_identity(raw_identity)
            if raw_identity is None or isinstance(identity, IndexLockIdentity):
                return ObservedIndexLock(identity, first_seen)
    return NoIndexLockObservation()


def read_state() -> VaultState:
    try:
        value = cast(object, json.loads(state_path().read_text()))
    except (OSError, ValueError):
        return VaultState(NeverPulled(), NoOutage())
    if not isinstance(value, dict):
        return VaultState(NeverPulled(), NoOutage())
    fields = cast(dict[str, object], value)
    good = timestamp(fields.get("last_good"))
    last_good = NeverPulled() if isinstance(good, NoSavedTimestamp) else LastGoodPull(good)
    raw_outage = fields.get("outage")
    if isinstance(raw_outage, dict):
        outage = cast(dict[str, object], raw_outage)
        since = timestamp(outage.get("since"))
        if isinstance(since, float):
            cause = outage.get("cause")
            detail = outage.get("detail", "")
            return VaultState(last_good, OpenOutage(
                cause if isinstance(cause, str) and cause in STOP_CAUSES else "command_failed",
                since, outage.get("asked") is True, detail if isinstance(detail, str) else "",
                read_index_lock(outage.get("index_lock")), title if isinstance(title := outage.get("title"), str) else None))
    return VaultState(last_good, NoOutage())


def write_state(state: VaultState) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    outage = state.outage
    stored_outage: dict[str, object] | None = None
    if isinstance(outage, OpenOutage):
        stored_outage = {"cause": outage.cause, "since": outage.since, "asked": outage.asked, "detail": outage.detail}
        if outage.title is not None:
            stored_outage["title"] = outage.title
        if isinstance(outage.index_lock, ObservedIndexLock):
            identity = outage.index_lock.identity
            stored_outage["index_lock"] = {"identity": identity.value if isinstance(identity, IndexLockIdentity) else None,
                                           "first_seen": outage.index_lock.first_seen}
    data = {
        "last_good": state.last_good.at if isinstance(state.last_good, LastGoodPull) else None,
        "outage": stored_outage,
    }
    write_text_atomic(path, json.dumps(data) + "\n")


@dataclass(frozen=True)
class StopQuestion:
    """The parts of the question that asks the user to repair a stopped sync."""

    ask: str
    context: str
    choices: tuple[str, str]
    recommend: str


def stop_details(outcome: PullStop) -> tuple[StopCause, str, StopQuestion]:
    match outcome:
        case VaultConflict(files):
            return ("conflict", f"The hanadocs merge has a conflict on Mac. Files: {', '.join(files)}.", StopQuestion(
                "On the Mac, run `git -C ~/rust/hanadocs merge --ff origin/main` and resolve the conflicts.",
                "Both copies changed the same content. The commits remain available.",
                ("Combine the edits and commit the result. This keeps the wanted content from both copies.",
                 "Choose one copy for each file and commit the result. This replaces the other copy's content."),
                "Combine the edits: the next hourly sync retries the merge."))
        case NotOnMain():
            return ("not_on_main", "The hanadocs vault on the Mac is not on main.", StopQuestion(
                "In a terminal on the Mac, select a branch for ~/rust/hanadocs.", "",
                ("Switch to main. The next hourly sync merges the vault.",
                 "Keep the current branch. The hourly sync remains stopped."),
                "Switch to main: the sync starts again."))
        case MacUnreachable():
            return ("mac_unreachable", "natedev cannot reach the Mac for the hanadocs sync for at least 24 hours.",
                    StopQuestion("Wake the Mac and connect it to the network.", "",
                                 ("Wake the Mac and connect it to the network. The next hourly sync retries.",
                                  "Keep the Mac offline. The Mac vault remains unchanged."),
                                 "Wake the Mac: the next hourly sync starts again."))
        case VaultLocked(detail):
            return ("vault_locked", f"A Git index lock stops the hanadocs sync on the Mac. Detail: {detail}", StopQuestion(
                "In a terminal on the Mac, examine ~/rust/hanadocs/.git/index.lock.", "",
                ("Let an active Git process finish. Remove the lock if no Git process uses it. The next hourly sync retries.",
                 "Keep the lock. The sync retries each hour."),
                "Remove an unused lock: the sync starts again."))
        case VaultCommandFailed(detail, machine):
            return ("command_failed", f"The hanadocs sync has an unknown command error on {machine}. Detail: {detail}",
                    StopQuestion("On natedev, read the buildlog.service log for the failing command and machine.",
                                 "",
                                 ("Repair the command error. The next hourly sync retries.",
                                  "Leave the error unresolved. The vault sync remains stopped."),
                                 "Repair the error: the sync starts again."))


STOPPED_SYNC_LOSS = ("While the sync is stopped, edits in the Mac vault do not reach GitHub, "
                     "and edits on GitHub do not reach the Mac vault.")


def question_text(since: float) -> str:
    """The question title: the outage start in the user zone, with the zone label."""
    return f"Hanadocs vault sync stopped, {shown_time(datetime.fromtimestamp(since, UTC), labeled=True)}"


@dataclass(frozen=True)
class Done:
    pass


@dataclass(frozen=True)
class Refused:
    detail: str


def outcome_of(result: subprocess.CompletedProcess[str] | None, accepted: frozenset[int]) -> Done | Refused:
    if result is None:
        return Refused("the command did not complete")
    return Done() if result.returncode in accepted else Refused(" ".join(failure_detail(result).split()))


def repository(folder: Path) -> Path | None:
    """The shared Git folder of the repository that holds the folder, or None outside a repository."""
    result = run(["git", "-C", str(folder), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                 COMMAND_TIMEOUT_S)
    return Path(result.stdout.strip()) if result is not None and result.returncode == 0 else None


def root_showrunner(rows: list[staff.StaffRow], home: Path | None,
                    repository_of: Callable[[Path], Path | None]) -> staff.StaffId | Refused:
    """The one root showrunner whose production document is in the repository of this code."""
    found = [row.id for row in rows if isinstance(row.parent, staff.StaffRoot) and isinstance(row.doc, staff.LiveDoc)
             and home is not None and repository_of(row.doc.path.parent) == home]
    if len(found) == 1:
        return found[0]
    return Refused(f"{len(found)} root showrunners have a production document in the repository {home}")


def owner() -> staff.StaffId | Refused:
    """The staff ID of the showrunner that owns the sync, read from staff at each use."""
    return root_showrunner(showrunners.showrunner_rows(staff.snapshot()), repository(Path(__file__).parent), repository)


def registration(command: str, *args: str) -> Done | Refused:
    if isinstance(receiver := owner(), Refused):
        return receiver
    result = run(["python3", str(REGISTRATION), command, "--production", receiver, *args], COMMAND_TIMEOUT_S)
    return outcome_of(result, frozenset((0,)))


def tell_owner(key: str, text: str) -> Done | Refused:
    """Send the owner one message for each key; a refused or failed send repeats on the next hour."""
    if isinstance(receiver := owner(), Refused):
        return receiver
    result = run(session_send.send_argv(
        "--to", receiver, "--from", "vault sync", "--key", key, "--once-per-key", "--text", text,
        urgent=False, send_script=SEND, python_interpreter="python3",
    ), COMMAND_TIMEOUT_S)
    return outcome_of(result, SEND_ACCEPTED)


def stop_message(cause: StopCause, reason: str, question: StopQuestion) -> str:
    return f"The hanadocs vault sync stopped ({cause}). {reason} Step: {question.ask}"


def ask_question(reason: str, question: StopQuestion, since: float, title: str) -> Done | Refused:
    opened = datetime.fromtimestamp(since, UTC)
    context = " ".join(part for part in (reason, question.context, STOPPED_SYNC_LOSS) if part)
    choices = [part for choice in question.choices for part in ("--choice", choice)]
    return registration(
        "ask",
        "--text", title, "--ask", question.ask, "--context", context, *choices,
        "--recommend", question.recommend, "--urgency", "soon",
        "--due", (opened + timedelta(days=1)).date().isoformat(),
    )


def withdraw_question(outage: OpenOutage) -> bool:
    title = outage.title if outage.title is not None else question_text(outage.since)
    return isinstance(registration("withdraw", "--item", title), Done)


def vault() -> int:
    with sync.sync_lock():
        paused = sync.read_pause()
        if isinstance(paused, sync.SyncPaused):
            print(f"buildlog vault: paused ({paused.why}); buildlog sync resume ends it")
            return 0
        return _vault_locked()


def observe_index_lock(outcome: PullStop, previous: ObservedIndexLock | NoIndexLockObservation,
                       now: float) -> ObservedIndexLock | NoIndexLockObservation:
    if not isinstance(outcome, VaultLocked):
        return NoIndexLockObservation()
    if isinstance(previous, ObservedIndexLock) and previous.identity == outcome.identity:
        return previous
    return ObservedIndexLock(outcome.identity, now)


def _vault_locked() -> int:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_suffix(".lock")):
        state = read_state()
        outcome = pull()
        now = time.time()
        if isinstance(outcome, DeferredSync):
            outage = state.outage
            if isinstance(outage, OpenOutage):
                outage = replace(outage, index_lock=NoIndexLockObservation())
            write_state(VaultState(LastGoodPull(now), outage))
            print("buildlog vault: " + outcome.reason)
            return 0
        if isinstance(outcome, (Pulled, Current)):
            write_state(VaultState(LastGoodPull(now), NoOutage()))
            description = f"buildlog vault: synced {outcome.commits} incoming commits" if isinstance(outcome, Pulled) else "buildlog vault: current"
            if isinstance(state.outage, OpenOutage) and state.outage.asked and not withdraw_question(state.outage):
                description += "; the question was not withdrawn"
            print(description)
            return 0
        cause, reason, question = stop_details(outcome)
        previous = state.outage
        outage = replace(previous, cause=cause, detail=reason) if isinstance(previous, OpenOutage) else OpenOutage(cause, now, False, reason)
        index_lock = observe_index_lock(outcome, outage.index_lock, now)
        outage = replace(outage, index_lock=index_lock)
        last_good = state.last_good.at if isinstance(state.last_good, LastGoodPull) else outage.since
        sleeping = isinstance(outcome, MacUnreachable) and now - last_good < UNREACHABLE_GRACE_S
        retrying_lock = isinstance(index_lock, ObservedIndexLock) and (
            now - index_lock.first_seen < conf.read("build_targets").number("vault.lock_question_age_s"))
        failures: list[str] = []
        if not sleeping and not retrying_lock:
            told = tell_owner(f"vault-stop:{int(outage.since)}:{cause}", stop_message(cause, reason, question))
            if isinstance(told, Refused):
                failures.append(f"the showrunner message failed: {told.detail}")
        if isinstance(previous, OpenOutage) and not outage.asked and not sleeping and not retrying_lock:
            title = question_text(outage.since)
            outage = replace(outage, asked=True, title=title)
            write_state(replace(state, outage=outage))
            asked = ask_question(reason, question, outage.since, title)
            if isinstance(asked, Refused):
                outage = replace(outage, asked=False, title=None)
                write_state(replace(state, outage=outage))
                failures.append(f"the question was refused: {asked.detail}")
                alerted = tell_owner(f"vault-ask-refused:{int(outage.since)}",
                                     f"The hanadocs vault stop question was refused. {asked.detail}")
                if isinstance(alerted, Refused):
                    failures.append(f"the refusal message failed: {alerted.detail}")
        else:
            write_state(replace(state, outage=outage))
        description = "Mac unreachable; the next hour retries" if sleeping else " ".join(reason.splitlines())
        if retrying_lock:
            description += "; the next hour retries"
        print("; ".join(["buildlog vault: stopped: " + description, *failures]))
        if failures:
            return 1
        return 0 if sleeping or retrying_lock or (not isinstance(outcome, VaultCommandFailed)
                                 and (outage.asked or isinstance(previous, NoOutage))) else 1
