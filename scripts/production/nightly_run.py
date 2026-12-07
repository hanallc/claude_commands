"""Parts of the nightly check that copies.py and gate.py share: the fetch with no prompt and the result pushes.

This module imports neither copies.py nor gate.py, so each one can use it.
"""

import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from scripts.lib import conf
from scripts.lib.build_steps import TYPE_CHECK_BRANCH, read_step_names
from scripts.production import nightly_schedule, showrunners
from scripts.production.gate_modules import GateRefused


def git(repo: Path, *arguments: str) -> str:
    """Run git with no prompt, so a cold credential fails at once."""
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never",
                   "GIT_SSH_COMMAND": os.environ.get("GIT_SSH_COMMAND", "ssh") + " -oBatchMode=yes"}
    result = subprocess.run(["git", "-C", str(repo), *arguments], env=environment, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=300, check=False)
    if result.returncode:
        raise GateRefused(f"nightly git {' '.join(arguments)}: {result.stderr.strip()}")
    return result.stdout.strip()


def send_push(branch: str, text_id: str, values: Callable[[], dict[str, str]], *, result_id: str = "") -> bool:
    """Send a push for the nightly branch when the push switch is on."""
    if branch != TYPE_CHECK_BRANCH:
        print(f"Nightly result push: not sent, because {branch} is not {TYPE_CHECK_BRANCH}", flush=True)
        return False
    if conf.read("gate").text("nightly_result_push") == "off":
        return False

    from scripts.lib.process_failure import failure_detail
    from scripts.message import send_budget
    from scripts.notify import push_texts, review

    key = f"nightly-result:{result_id}" if result_id else "nightly-result"
    command = push_texts.user_send_argv(push_texts.render(text_id, **values()), key=key)
    if result_id:
        # Keep the key valid if the sender accepts the push and the gate cannot save the receipt.
        command.extend(["--repeat-minutes", str(timedelta.max.days * 1440)])
    sent = subprocess.run(command, capture_output=True, text=True, check=False,
                          timeout=send_budget.user_seconds(review.user_send_seconds()))
    if sent.returncode:
        raise GateRefused(failure_detail(sent))
    print("Nightly result push: " + next(iter(sent.stdout.splitlines()), ""), flush=True)
    return True


def not_run_reason(error: BaseException) -> str:
    """Put the error on one line with no final period, or name its class when it has no text."""
    return " ".join(str(error).split()).rstrip(".") or type(error).__name__


@dataclass(frozen=True)
class FailedTestModules:
    names: tuple[str, ...]
    omitted: int

    def summary(self, room: int | None = None) -> str:
        prefix, separator = "failed in ", ", "
        count = len(self.names)
        total = count + self.omitted
        length = len(prefix) + sum(map(len, self.names)) + (count - 1) * len(separator)
        while count:
            omitted = total - count
            suffix = f" and {omitted} more" if omitted else ""
            if room is None or length + len(suffix) <= room:
                return prefix + separator.join(self.names[:count]) + suffix
            count -= 1
            length -= len(separator) + len(self.names[count])
        return f"{total} failed modules" if total != 1 else "1 failed module"


def unassigned_values(types: str, tests: str, minutes: int,
                      failed_modules: FailedTestModules | None) -> dict[str, str]:
    """Fit complete module names and the omitted count in the phone push."""
    values = {"types": types, "tests": tests, "minutes": str(minutes)}
    if failed_modules is None and not tests.startswith("failed in "):
        return values

    from scripts.notify import push_texts
    from scripts.notify.phone_footer import phone_message_limit

    empty = push_texts.render("nightly.unassigned", **(values | {"tests": ""}))
    room = phone_message_limit(empty.sender, empty.id) - len(empty.phone_message)
    if failed_modules is not None:
        values["tests"] = failed_modules.summary(room)
    elif len(tests) > room:
        # A legacy record stores the names as one string.
        values["tests"] = "failed"
    return values


def not_run_values(reason: str) -> dict[str, str]:
    """Fit the reason in the phone message room of the nightly.not_run push."""
    from scripts.notify import push_texts
    from scripts.notify.phone_footer import phone_message_limit
    values = {"action": "", "reason": "", "next_run": nightly_schedule.nightly_next_run()}
    empty = push_texts.render("nightly.not_run", **values)
    room = phone_message_limit(empty.sender, empty.id) - len(empty.message)
    values["reason"] = reason[:max(0, room)].rstrip(" .")
    return values


CGROUP_FILE = Path("/proc/self/cgroup")


def log_place(cgroup: Path = CGROUP_FILE) -> str:
    """Name where this run's log is: the journal of its systemd service, or the output of this process."""
    try:
        groups = cgroup.read_text()
    except OSError:
        groups = ""
    for line in groups.splitlines():
        parts = line.rsplit(":", 1)[-1].split("/")
        if services := [part for part in parts if part.endswith(".service") and not part.startswith("user@")]:
            scope = "--user " if any(part.startswith("user@") for part in parts) else ""
            return f"journalctl {scope}-u {services[-1]}"
    return f"the output of process {os.getpid()}"


def tell_not_run(branch: str, production: str, reason: str) -> None:
    """Send the not-run push, and tell the production owner the failed job, the error and the log place."""
    try:
        _ = send_push(branch, "nightly.not_run", lambda: not_run_values(reason))
    except Exception as error:
        print("Nightly result push could not be sent: " + " ".join(str(error).split()), flush=True)
    try:
        owner = showrunners.owner_for(production)
        job = read_step_names().shown("test-nightly")
        outcome = showrunners.tell(owner.name, f"gate-nightly-not-run:{branch}",
                                   f"The {job} job gave no result on {branch}. {reason}. Log: {log_place()}.")
        print(f"Nightly notice: {outcome}", flush=True)
    except (OSError, ValueError) as error:
        print("Nightly notice could not be sent: " + " ".join(str(error).split()), flush=True)
