"""Check the console once and send one urgent alert for each outage."""
from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import TYPE_CHECKING, cast

from scripts.alerts import switch
from scripts.lib import atomic_file, conf, process_stop, user_zone
from scripts.message import send_result, session_send
from scripts.review_links.for_you import console_address

if TYPE_CHECKING:
    from scripts.production import duty_alert

CONSOLE_DOWN_ALERT = 81


class Health(Enum):
    ANSWERS = ""
    NO_ANSWER = "The console does not answer."
    READ_TIMEOUT = "The console does not answer within the time limit."
    NO_WRITES = "The disk refuses writes."
    NOT_READ = "The address read did not end, so nothing asked the console."


def health(no_answer_seconds: int) -> Health:
    try:
        address = console_address()
        # A server that is only slow can accept the connection late.
        connection = HTTPConnection(address.host, address.port, timeout=no_answer_seconds)
        try:
            connection.request("GET", "/console/health")
            return read_health(connection, no_answer_seconds)
        finally:
            connection.close()
    except TimeoutError:
        return Health.READ_TIMEOUT
    except subprocess.TimeoutExpired:
        return Health.NOT_READ
    except (HTTPException, OSError, ValueError, subprocess.SubprocessError):
        return Health.NO_ANSWER


def read_health(connection: HTTPConnection, no_answer_seconds: int) -> Health:
    if connection.sock is None:
        return Health.NO_ANSWER
    _ = connection.sock.settimeout(no_answer_seconds)
    try:
        response = connection.getresponse()
        # A server from before the health check answers with 404.
        if response.status in (200, 404):
            return Health.ANSWERS
        if response.status == 503:
            body = cast(object, json.loads(response.read()))
            if isinstance(body, dict) and cast(dict[str, object], body).get("code") == "console_down":
                return Health.NO_WRITES
    except TimeoutError:
        return Health.READ_TIMEOUT
    return Health.NO_ANSWER


@dataclass(frozen=True)
class Outage:
    since: datetime
    sent: bool

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        state = "sent" if self.sent else "pending"
        atomic_file.write_text_atomic(path, f"{state} {self.since.isoformat()}\n")


def outage(path: Path, now: datetime) -> Outage:
    try:
        state, stamp = path.read_text().strip().split()
        since = datetime.fromisoformat(stamp)
        if state in ("pending", "sent") and since.tzinfo is not None:
            return Outage(since, state == "sent")
    except (OSError, ValueError):
        pass
    first = Outage(now, False)
    first.save(path)
    return first


def service_state() -> str:
    try:
        result = subprocess.run(["systemctl", "--user", "is-active", "review-links.service"],
                                capture_output=True, text=True, timeout=2, check=False,
                                env=process_stop.user_systemd_environment())
        return result.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def send_alert(recipient: duty_alert.Recipient, since: datetime, cause: Health, key: str) -> bool:
    stamp = since.astimezone(user_zone.user_zone()).strftime("%Y-%m-%d %H:%M:%S %Z")
    text = f"The console has been down since {stamp}. {cause.value} The console service state is {service_state()}."
    # send.py refuses --once-per-key for an urgent send. This window is longer than an outage.
    command = session_send.send_argv("--to", recipient.address, "--from", "Console watch", "--key", key,
                                     "--repeat-minutes", "52560000", "--text", recipient.message(text), urgent=True)
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=10, check=False,
                                env=session_send.notice_environment())
    except (OSError, subprocess.SubprocessError) as error:
        print(f"Cannot send the console alert. {error}", file=sys.stderr)
        return False
    # A skip means that the sender already has this alert.
    if send_result.delivered_or_kept(result.returncode, result.stdout, accept_skipped=True):
        return True
    print(f"Cannot send the console alert. {result.stderr.strip()}", file=sys.stderr)
    return False


def check(now: datetime) -> None:
    path = Path(process_stop.user_systemd_environment()["XDG_RUNTIME_DIR"]) / "alerts/console-down"
    settings = conf.read("review_links")
    cause = health(settings.whole("console_down.no_answer_seconds"))
    if cause is Health.NOT_READ:
        print(cause.value, file=sys.stderr)
        return
    if cause is Health.ANSWERS:
        try:
            path.unlink(missing_ok=True)
        except OSError as error:
            print(f"Cannot clear the console outage state. {error}", file=sys.stderr)
        return
    try:
        current = outage(path, now)
    except OSError as error:
        # The next tick cannot measure the delay without the first failure time.
        print(f"Cannot save the console outage state. {error}", file=sys.stderr)
        current = Outage(now, False)
        key = f"console-down-unsaved-{now:%Y-%m-%d}"
    else:
        key = f"console-down-{int(current.since.timestamp())}"
        delay = timedelta(seconds=settings.whole("console_down.alert_after_seconds"))
        if current.sent or (cause is not Health.READ_TIMEOUT and now - current.since < delay):
            return
    if not switch.allowed(CONSOLE_DOWN_ALERT):
        return
    # Only an alert needs the staff record.
    from scripts.production import duty_alert

    try:
        recipient = duty_alert.configured(settings, "console_down.alert_recipient")
    except (OSError, ValueError) as error:
        # The next tick tries again.
        print(f"Cannot route the console alert. {error}", file=sys.stderr)
        return
    if send_alert(recipient, current.since, cause, key):
        try:
            Outage(current.since, True).save(path)
        except OSError as error:
            print(f"Cannot save the console alert receipt. {error}", file=sys.stderr)


if __name__ == "__main__":
    check(datetime.now(UTC))
