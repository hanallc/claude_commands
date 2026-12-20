"""Check stable Rust daily and trial a newer release without touching hana's checkout."""

from __future__ import annotations

import json
import os
import re
import signal
import stat
import subprocess
import sys
import tomllib
import urllib.request
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, Literal, TypedDict, cast

from scripts.alerts import switch
from scripts.buildlog import store
from scripts.message import send_budget
from scripts.lib import process_group

from scripts.build_hold import override_guard
from scripts.copies import copies
from scripts.lib import cargo_output, conf, scratch
from scripts.notify import review
from scripts.notify.push_texts import RenderedPush
from scripts.production import session_staff, staff
from scripts.production.production_doc import Refusal

CHANNEL_URL = "https://static.rust-lang.org/dist/channel-rust-stable.toml"
HOLD_DIR = Path.home() / ".local/state/build-hold"
TRIAL_HEADROOM_GIB = 50
GIB = 2**30


class TrialWaiting(TypedDict):
    status: Literal["waiting"]
    version: str
    reason: str


class TrialFinished(TypedDict):
    status: Literal["finished"]
    version: str
    warnings: int
    warning_crates: int
    errors: int
    error_crates: int
    mend_builds: bool
    target_gib: float
    mend_target_gib: float


class TrialFailed(TypedDict):
    status: Literal["failed"]
    version: str
    step: str
    reason: str
    target_gib: float
    mend_target_gib: float


TrialOutcome = TrialWaiting | TrialFinished | TrialFailed


class ReleaseState(TypedDict):
    check_day: str
    stable_version: str
    release_date: str
    pin: str | None
    trial: TrialOutcome
    text_sent: bool


RunCommand = Callable[[list[str], Path | None, dict[str, str], int], subprocess.CompletedProcess[str]]


def state_path() -> Path:
    return store.root() / "rust_release.json"


def read_state() -> ReleaseState | None:
    try:
        return cast(ReleaseState, json.loads(state_path().read_text()))
    except (OSError, ValueError):
        return None


def write_state(state: ReleaseState) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".tmp")
    _ = partial.write_text(json.dumps(state, indent=2) + "\n")
    _ = partial.replace(path)


def fetch_channel_file() -> bytes:
    with cast(BinaryIO, urllib.request.urlopen(CHANNEL_URL, timeout=30)) as response:
        return response.read()


def release_holder() -> str:
    """Give the name of the showrunner that holds rust-release-alerts; read it at each use."""
    try:
        return staff.require_duty_holder(staff.local_snapshot(), staff.Duty.RUST_RELEASE_ALERTS).name
    except (staff.StaffRefused, OSError, ValueError) as error:
        raise Refusal(str(error)) from error


def release_checkout() -> session_staff.CheckoutGit:
    """Give the duty holder's checkout: its branch gives the pin and the trial revision."""
    return session_staff.showrunner_git(session_staff.local_showrunner_document(release_holder()))


def pinned_version() -> str | None:
    try:
        production = release_checkout()
    except Refusal as error:
        print(f"rust release: {error}", file=sys.stderr)
        return None
    result = subprocess.run(
        ["git", "-C", str(production.folder), "show", f"refs/remotes/origin/{production.branch}:rust-toolchain.toml"],
        capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        return None
    toolchain = mapping(mapping(cast(object, tomllib.loads(result.stdout))).get("toolchain"))
    channel = toolchain.get("channel")
    if not isinstance(channel, str):
        return None
    try:
        _ = version_key(channel)
    except ValueError:
        return None
    return channel


def run_process(args: list[str], cwd: Path | None, env: dict[str, str], timeout: int) -> subprocess.CompletedProcess[str]:
    with subprocess.Popen(args, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, stdin=subprocess.DEVNULL, start_new_session=True, pass_fds=copies.COMMAND_LOCKS.get()) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            try:
                process_group.send_process_group(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout, stderr = process.communicate()
            raise subprocess.TimeoutExpired(args, timeout, output=stdout, stderr=stderr) from error
        return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


def free_space_gib() -> float:
    paths = [Path.home(), copies.gates_root()]
    try:
        folder = release_checkout().folder
    except Refusal as error:
        print(f"rust release: {error}", file=sys.stderr)
    else:
        paths.append(folder)
        roots = cargo_output.read_cargo_output_roots(folder)
        if isinstance(roots, cargo_output.CargoOutputRoots):
            paths.extend((roots.target_directory, roots.build_directory))
    devices: dict[int, float] = {}
    for path in paths:
        while not path.exists() and path != path.parent:
            path = path.parent
        device = path.stat().st_dev
        if device not in devices:
            disk = os.statvfs(path)
            devices[device] = disk.f_bavail * disk.f_frsize / GIB
    return min(devices.values())


def build_hold_active(folder: Path = HOLD_DIR) -> bool:
    override_guard.refuse_overrides(Path(__file__), "buildlog/rust_release.py")
    try:
        for entry in folder.iterdir():
            try:
                if stat.S_ISREG(entry.stat(follow_symlinks=False).st_mode):
                    return True
            except FileNotFoundError:
                continue
    except FileNotFoundError:
        pass
    return False


def cargo_building() -> bool:
    result = subprocess.run(
        ["pgrep", "-u", str(os.getuid()), "^(cargo|rustc|cargo-nextest)$"],
        capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL,
    )
    return bool(result.stdout.strip()) or result.returncode not in (0, 1)


# The Rust release row on the Alerts page (scripts/alerts/registry.py).
RUST_RELEASE_ALERT = 19


def send_release_text(push: RenderedPush) -> bool:
    """Push the release check result. A switched-off alert counts as sent."""
    from scripts.notify.push_texts import user_send_argv

    if not switch.allowed(RUST_RELEASE_ALERT):
        return True
    command = user_send_argv(push)
    result = subprocess.run(command, capture_output=True, text=True,
                            timeout=send_budget.user_seconds(review.user_send_seconds()), stdin=subprocess.DEVNULL)
    return result.returncode == 0


def version_key(version: str) -> tuple[int, ...]:
    parts = version.split(".")
    if len(parts) not in (2, 3) or any(not part or not part.isascii() or not part.isdecimal() for part in parts):
        raise ValueError(f"invalid Rust toolchain channel: {version}")
    return tuple(int(part) for part in parts)


def newer_than_pin(stable: str, pin: str) -> bool:
    pinned = version_key(pin)
    return version_key(stable)[:len(pinned)] > pinned


def stable_release(channel: bytes) -> tuple[str, str]:
    data = mapping(cast(object, tomllib.loads(channel.decode())))
    package = mapping(mapping(data["pkg"])["rust"])
    return str(package["version"]).split()[0], str(data["date"])


def mapping(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def free_floor_gib() -> float:
    try:
        key = "sweep_free_floor_gib"
        floor = conf.read("lint").values(key).get(key)
        return 0.0 if floor is None else max(0.0, float(conf.decimal(floor)))
    except ValueError:
        return 0.0


def waiting_reason(held: Callable[[], bool], building: Callable[[], bool], free_gib: Callable[[], float]) -> str:
    if held():
        return "build hold active"
    if building():
        return "cargo build active"
    free = free_gib()
    needed = free_floor_gib() + TRIAL_HEADROOM_GIB
    if free < needed:
        return f"{free:.0f} GiB free, needs {needed:.0f}"
    return ""


def trial_environment() -> dict[str, str]:
    env = dict(os.environ)
    if not env.get("CARGO_MAKEFLAGS"):
        try:
            mode = os.stat("/dev/steve").st_mode
            if stat.S_ISCHR(mode) and os.access("/dev/steve", os.R_OK | os.W_OK):
                env["CARGO_MAKEFLAGS"] = "--jobserver-auth=fifo:/dev/steve"
        except OSError:
            pass
    return env


def first_error(result: subprocess.CompletedProcess[str]) -> str:
    for line in result.stderr.splitlines():
        if "error" in line.lower():
            return line.strip()
    for line in result.stdout.splitlines():
        try:
            entry = mapping(cast(object, json.loads(line)))
        except ValueError:
            entry = {}
        message = mapping(entry.get("message"))
        if entry.get("reason") == "compiler-message" and message.get("level") == "error":
            rendered = message.get("rendered", message.get("message", ""))
            if isinstance(rendered, str) and rendered.strip():
                return rendered.strip().splitlines()[0]
        if "error" in line.lower():
            return line.strip()
    return next((line.strip() for line in (result.stderr + "\n" + result.stdout).splitlines() if line.strip()), f"exit {result.returncode}")


def diagnostic_counts(output: str) -> tuple[int, int, int, int]:
    seen: set[tuple[str, str, str, str, str]] = set()
    crates: dict[str, set[str]] = {"warning": set(), "error": set()}
    totals = {"warning": 0, "error": 0}
    for line in output.splitlines():
        try:
            item = mapping(cast(object, json.loads(line)))
        except ValueError:
            continue
        if item.get("reason") != "compiler-message":
            continue
        message = mapping(item.get("message"))
        if message.get("level") not in totals:
            continue
        level = cast(str, message["level"])
        package = str(item.get("package_id", "unknown"))
        code = message.get("code")
        lint = str(mapping(code).get("code", ""))
        spans = message.get("spans")
        primary: dict[str, object] = {}
        if isinstance(spans, list):
            for span in cast(list[object], spans):
                candidate = mapping(span)
                if candidate.get("is_primary"):
                    primary = candidate
                    break
        key = (package, level, lint, str(primary.get("file_name", "")), f"{primary.get('line_start', '')}:{primary.get('column_start', '')}:{primary.get('line_end', '')}:{primary.get('column_end', '')}")
        if key in seen:
            continue
        seen.add(key)
        totals[level] += 1
        crates[level].add(package)
    return totals["warning"], len(crates["warning"]), totals["error"], len(crates["error"])


def directory_gib(path: Path, excluded: tuple[Path, ...] = ()) -> float:
    if not path.exists():
        return 0.0
    return sum(entry.stat().st_size for entry in path.rglob("*")
               if entry.is_file() and not any(entry.resolve().is_relative_to(root) for root in excluded)) / GIB


def trial_output_gib(clone: Path) -> tuple[float, float]:
    """Count each physical output root once, including saved external intermediates."""
    saved = scratch.save_cargo_outputs(clone)
    roots = {clone / "target"}
    for output in saved:
        roots.update((output.roots.target_directory, output.roots.build_directory))
    mend = clone / "target/mend-target"
    roots = {root.resolve() for root in roots if not root.resolve().is_relative_to(mend.resolve())}
    outer = [root for root in roots if not any(root != parent and root.is_relative_to(parent) for parent in roots)]
    return sum(directory_gib(root, (mend.resolve(),)) for root in outer), directory_gib(mend)


def trial_step_was_killed(result: subprocess.CompletedProcess[str]) -> bool:
    if result.returncode == 0:
        return False
    return result.returncode >= 128 or result.returncode in (-9, -15) or bool(
        re.search(r"SIG(?:KILL|TERM)|signal:? (?:9|15)\b", result.stdout + "\n" + result.stderr)
    )


class TrialDeferred(Exception):
    """The trial must keep its version pending until another night."""


def trial_release(version: str, run_command: RunCommand, held: Callable[[], bool]) -> TrialOutcome:
    env = trial_environment()
    step = "toolchain"
    target_gib = mend_target_gib = 0.0

    def run(label: str, args: list[str], cwd: Path | None, step_env: dict[str, str],
            timeout: int) -> subprocess.CompletedProcess[str]:
        nonlocal step, target_gib, mend_target_gib
        step = label
        if held():
            raise TrialDeferred("build hold active")
        try:
            result = run_command(args, cwd, step_env, timeout)
        finally:
            if cwd is not None:
                target_gib, mend_target_gib = trial_output_gib(cwd)
                mend_target = cwd / "target/mend-target"
                if mend_target.is_dir() and not mend_target.is_symlink():
                    scratch.mark_cargo_cache(mend_target)
        if held():
            raise TrialDeferred("build hold active")
        if trial_step_was_killed(result):
            raise TrialDeferred(f"{step} killed; retry next night")
        return result

    def failed(reason: str) -> TrialFailed:
        return {"status": "failed", "version": version, "step": step, "reason": reason,
                "target_gib": target_gib, "mend_target_gib": mend_target_gib}

    try:
        toolchain = run("toolchain", ["rustup", "toolchain", "install", version, "--profile", "minimal",
                                      "--component", "clippy", "--component", "rustc-dev"], None, env, 1800)
        if toolchain.returncode:
            return failed(first_error(toolchain))
        step = "revision"
        production = release_checkout()
        revision = run("revision", ["git", "-C", str(production.folder), "rev-parse",
                                    f"refs/remotes/origin/{production.branch}"], None, env, 30)
        if revision.returncode:
            return failed(first_error(revision))
        step = "checkout"
        if held():
            raise TrialDeferred("build hold active")
        # The raw Cargo commands are OtherCommand and have no first queue step.
        with copies.standing("toolchain-trial", production.repository, copies.CommittedSource(revision.stdout.strip()), step="toolchain-trial") as checkout:
            _ = scratch.save_cargo_outputs(checkout)
            clippy_env = env | {
                "CARGO_INCREMENTAL": "0", "CARGO_TARGET_DIR": str(checkout / "target"),
                "CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUSTFLAGS": "-C link-arg=-fuse-ld=mold -C target-cpu=x86-64-v3",
            }
            clippy = run("clippy", ["nix", "develop", ".#ci", "-c", "cargo", f"+{version}", "clippy",
                                    "--workspace", "--all-targets", "--all-features", "--message-format=json"],
                         checkout, clippy_env, 7200)
            warnings, warning_crates, errors, error_crates = diagnostic_counts(clippy.stdout)
            if clippy.returncode and errors == 0:
                return failed(first_error(clippy))
            mend_env = env | {"RUSTC_BOOTSTRAP": "1", "CARGO_TARGET_DIR": str(checkout / "target/mend-target"),
                              "CARGO_BUILD_BUILD_DIR": str(checkout / "target/mend-target/intermediates")}
            mend = run("cargo-mend", ["cargo", f"+{version}", "install", "--path",
                                      str(Path.home() / "rust/cargo-liner/crates/cargo-mend"),
                                      "--root", str(checkout / "target" / "mend-root")], checkout, mend_env, 3600)
            return {"status": "finished", "version": version, "warnings": warnings,
                    "warning_crates": warning_crates, "errors": errors, "error_crates": error_crates,
                    "mend_builds": mend.returncode == 0, "target_gib": target_gib, "mend_target_gib": mend_target_gib}
    except TrialDeferred as error:
        return {"status": "waiting", "version": version, "reason": str(error)}
    except (copies.CopyError, OSError, Refusal, subprocess.SubprocessError) as error:
        return failed(str(error).splitlines()[0])


def count_phrase(number: int, crates: int, kind: str) -> str:
    return f"{number} {kind}{'' if number == 1 else 's'} in {crates} crate{'' if crates == 1 else 's'}"


def trial_text(trial: TrialOutcome) -> str:
    if trial["status"] == "waiting":
        return f"trial waiting: {trial['reason']}"
    if trial["status"] == "failed":
        return f"trial failed: {trial['step']}: {trial['reason']}"
    parts = [count_phrase(trial["warnings"], trial["warning_crates"], "new warning")]
    if trial["errors"]:
        parts.append(count_phrase(trial["errors"], trial["error_crates"], "error"))
    parts.append("cargo-mend builds" if trial["mend_builds"] else "cargo-mend does not build")
    return ", ".join(parts)


def release_push(version: str, pin: str, trial: TrialOutcome, session: str) -> RenderedPush:
    from scripts.notify.push_texts import render

    if trial["status"] != "finished":
        raise ValueError("incomplete compiler trials are log notes, not user pushes")
    if trial["errors"]:
        return render("rust.errors", version=version, pin=pin, session=session, errors=str(trial["errors"]),
                      warnings=str(trial["warnings"]))
    if not trial["mend_builds"]:
        return render("rust.repair_failed", version=version, pin=pin, session=session)
    if trial["warnings"]:
        return render("rust.warnings", version=version, pin=pin, session=session, warnings=str(trial["warnings"]))
    return render("rust.passed", version=version, pin=pin, session=session)


def report_line() -> list[str]:
    state = read_state()
    if state is None or state["pin"] is None or not newer_than_pin(state["stable_version"], state["pin"]):
        return []
    trial = state["trial"]
    if trial["status"] == "waiting":
        result = f"waiting, {trial['reason']}"
    elif trial["status"] == "failed":
        result = f"failed, {trial['step']}: {trial['reason']}"
    else:
        result = trial_text(trial)
    release_day = datetime.fromisoformat(state["release_date"]).strftime("%m-%d")
    return [f"Rust {state['stable_version']} out since {release_day}; hana on {state['pin']}. Trial: {result}."]


def check_release(
    *,
    fetch_channel: Callable[[], bytes] = fetch_channel_file,
    read_pin: Callable[[], str | None] = pinned_version,
    run_command: RunCommand = run_process,
    now: Callable[[], datetime] = datetime.now,
    free_gib: Callable[[], float] = free_space_gib,
    held: Callable[[], bool] = build_hold_active,
    building: Callable[[], bool] = cargo_building,
    send_text: Callable[[RenderedPush], bool] = send_release_text,
) -> int:
    pin = read_pin()
    if pin is not None:
        try:
            _ = version_key(pin)
        except ValueError:
            pin = None
    state = read_state()
    if pin is None:
        if state is not None:
            state["pin"] = None
            write_state(state)
        return 0
    today = now()
    fetch_failed = False
    if state is None or state["check_day"] != today.date().isoformat():
        try:
            version, release_date = stable_release(fetch_channel())
        except (OSError, ValueError, KeyError, TypeError) as error:
            store.note_error(f"rust release channel: {error}")
            if state is None:
                return 1
            fetch_failed = True
        else:
            previous = state
            fresh: ReleaseState = {
                "check_day": today.date().isoformat(), "stable_version": version, "release_date": release_date,
                "pin": pin,
                "trial": previous["trial"] if previous and previous["trial"]["version"] == version else {"status": "waiting", "version": version, "reason": "awaiting quiet hours"},
                "text_sent": previous["text_sent"] if previous and previous["stable_version"] == version else False,
            }
            state = fresh
    state["pin"] = pin
    if not newer_than_pin(state["stable_version"], pin):
        write_state(state)
        return int(fetch_failed)
    if 2 <= today.hour < 5 and state["trial"]["status"] == "waiting":
        reason = waiting_reason(held, building, free_gib)
        state["trial"] = {"status": "waiting", "version": state["stable_version"], "reason": reason} if reason else trial_release(state["stable_version"], run_command, held)
    write_state(state)
    if 2 <= today.hour < 5 and state["trial"]["status"] == "waiting":
        print(f"Rust {state['stable_version']} trial is waiting: {state['trial']['reason']}")
    elif 2 <= today.hour < 5 and state["trial"]["status"] == "failed":
        print(f"Rust {state['stable_version']} trial could not complete: {state['trial']['reason']}")
    elif 2 <= today.hour < 5 and not state["text_sent"]:
        try:
            push = release_push(state["stable_version"], pin, state["trial"], release_holder())
        except Refusal as error:
            store.note_error(f"rust release text: {error}")
            return 1
        try:
            sent = send_text(push)
        except (OSError, subprocess.SubprocessError) as error:
            store.note_error(f"rust release text: {error}")
            return 1
        if not sent:
            store.note_error("rust release text failed")
            return 1
        state["text_sent"] = True
        write_state(state)
    return int(fetch_failed)
