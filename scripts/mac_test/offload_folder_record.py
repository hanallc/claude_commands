"""Hold the fixed checkout and its record during the clearance scan."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
import fcntl
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys

from scripts.lib import build_folders
from scripts.lib.atomic_file import sync_folder
from scripts.lib.mac_process_executable import MacProcessExecutable
from scripts.mac_test import eligibility, mac_transport
from scripts.mac_test.eligibility import KnownRepository
from scripts.mac_test.mac_transport import CommandOutput
from scripts.mac_test.mirror_root import MacMirrorRoot

HOST_PLATFORM = sys.platform
# The caller names the seconds without a sign of life that end the folder holder.
CALLER_WAIT_ENVIRONMENT = "MAC_HOLD_CALLER_WAIT_SECONDS"
CALLER_ALIVE = b"."
FOLDER_CONFIRMED = b"build_folder_confirmed\n"
FOLDER_CONFIRMED_WITH_CALLER_WAIT = b"build_folder_confirmed caller_wait\n"
# Only a caller that requests the folder understands the extended confirmation.
TEMP_REQUEST = "MAC_HOLD_RUN_TEMP"
TEMP_CONFIRMATION = b"build_folder_confirmed caller_wait temp="


def reset_run_temp(checkout: Path, record: Path, *, prepare: bool) -> Path:
    """The fixed lease and dispatch fence reserve one name per repository."""
    fences = record.parent.parent
    state = Path.home() / ".local/state"
    if fences.name != "dispatch-fences" or not (
            fences.parent == state / "mac-test" or fences.parent.parent == state / "build-targets"):
        raise ValueError(f"{record} is outside the Mac dispatch fences")
    path = fences.parent / "t" / checkout.parent.name
    with build_folders.authorized_removal_parent(path, root=Path.home(), create=prepare) as parent:
        if parent.contains(path.name):
            info = parent.check_entry(path.name)
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"{path} is not a real directory")
            build_folders.CheckedRemovalTree(path, parent, info).remove(repair_access=True)
        if prepare:
            os.mkdir(path.name, 0o700, dir_fd=parent.directory)
            if stat.S_IMODE(parent.check_entry(path.name).st_mode) != 0o700:
                raise PermissionError(f"{path} needs mode 0700")
    return path


def prepare_run_temp(checkout: Path, record: Path) -> bytes:
    try:
        answer = str(reset_run_temp(checkout, record, prepare=True))
    except (OSError, ValueError, RecursionError) as error:
        answer = "failed " + " ".join(str(error).splitlines())
    return TEMP_CONFIRMATION + answer.encode(errors="replace") + b"\n"


def remove_run_temp(checkout: Path, record: Path) -> None:
    """A failed removal leaves the same name for the next preparation."""
    if checkout.name == "mac-linux" or record.parent.parent.name != "dispatch-fences":
        return
    try:
        _ = reset_run_temp(checkout, record, prepare=False)
    except FileNotFoundError:
        return
    except (OSError, ValueError, RecursionError) as error:
        detail = " ".join(str(error).splitlines())
        print(f"mac_trim=status=1 detail=temporary folder removal failed: {detail}", file=sys.stderr, flush=True)


def finish_disconnected_run(checkout: Path, record: Path) -> None:
    """Wait for the last copy of descriptor 8. Keep the fence for verdict recovery."""
    fence = record.with_suffix(".lock")
    try:
        with fence.open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if os.path.samestat(fence.stat(), os.fstat(lock.fileno())):
                remove_run_temp(checkout, record)
    except FileNotFoundError:
        # Another clearance already retired this fence.
        return


def extended_regex_literal(text: str) -> str:
    """Match text literally in pgrep's and awk's extended regular expressions.

    A character that is special inside a bracket (`]`, `^`, `\\`) matches any
    character instead, which can only widen the selection by that position.
    """
    return "".join(
        character if character.isalnum() or character in "_-/"
        else "." if character in "]^\\"
        else f"[{character}]"
        for character in text
    )


def hold_fixed_folder_changes(checkout: Path, record: Path) -> AbstractContextManager[build_folders.PublicationHold]:
    """Hold the fixed checkout, its keep file, and its dispatch record."""
    return build_folders.hold_path_changes((checkout, build_folders.copy_keep_file(checkout),
                                            record, record.with_suffix(".lock")))


@contextmanager
def retire_fixed_offload_fence(fence: Path) -> Generator[None]:
    """Exclude source and test work during clearance. Retire the fence on success."""
    try:
        lock = fence.open("r")
    except FileNotFoundError:
        yield
        return
    with lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not os.path.samestat(fence.stat(), os.fstat(lock.fileno())):
            raise BlockingIOError(f"{fence}: the dispatch fence changed")
        yield
        fence.unlink(missing_ok=True)


def capture_fixed_folder_scan(command: list[str], *, timeout: float | None = None) -> CommandOutput:
    """Capture the scan receipt with its original line boundaries."""
    from scripts.lib import process_supervisor

    if timeout is None:
        timeout = eligibility.read_target_settings().number("leftover_timeout_s")
    with process_supervisor.launch(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=False,
                                  pass_fds=build_folders.held_build_folder_descriptors()) as scan:
        output, errors = scan.communicate(timeout=timeout)
        status = scan.wait(0)
    diagnostics = errors.decode(errors="replace")
    if HOST_PLATFORM == "linux":
        remaining: list[str] = []
        for line in diagnostics.splitlines(keepends=True):
            if re.fullmatch(r"Linux clearance scan skipped [0-9]+ processes\n", line):
                print(line, end="", file=sys.stderr, flush=True)
            else:
                remaining.append(line)
        diagnostics = "".join(remaining)
    return CommandOutput(status, output.decode(errors="replace"), diagnostics)


def mac_open_file_holders_remain(output: str) -> bool:
    """Keep command matches and open-file holders with unverified executables."""
    pids = output.splitlines()
    if not pids:
        return False
    if "command-match" in pids:
        return True
    try:
        executable = MacProcessExecutable()
    except (AttributeError, OSError):
        return True
    for text in pids:
        if not text.isascii() or not text.isdecimal():
            return True
        try:
            pid = int(text)
        except ValueError:
            return True
        try:
            if pid <= 0 or not executable(pid).startswith("/System/"):
                return True
        except OSError:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            except (OSError, OverflowError):
                pass
            return True
    return False


class AllMirrors:
    """Every repository's mirror on the Mac."""


MirrorScope = KnownRepository | AllMirrors
ALL_MIRRORS = AllMirrors()


@dataclass(frozen=True)
class UnresolvedLeftoverCount:
    """Process evidence cannot establish the number of remaining processes."""


@dataclass(frozen=True)
class LeftoversEnded:
    """Both selectors completed and found no remaining remote work."""


@dataclass(frozen=True)
class LeftoversRemain:
    """The cleanup found remaining work with this count or an unresolved count."""
    count: int | UnresolvedLeftoverCount


@dataclass(frozen=True)
class LeftoverCheckFailed:
    """The reason explains why the cleanup check failed."""
    reason: str


LeftoverCheckResult = LeftoversEnded | LeftoversRemain | LeftoverCheckFailed


@dataclass(frozen=True)
class SavedOffloadFolder:
    """This remote record names the checkout of an earlier attempt."""
    path: Path


SELECT_LEFTOVERS = 'leftover_pids=$(select_leftovers) || exit "$?"\n'


COUNT_LEFTOVERS = r'''leftover_count=$(printf '%s\n' "$leftover_pids" | awk 'NF { count++ } END { print count+0 }') || exit 1
printf 'leftovers=%s\nrc=0\n' "$leftover_count"
'''


def parse_leftover_check(output: str) -> LeftoverCheckResult:
    receipt = mac_transport.read_mac_status(0, output, "", final_marker=True)
    if not isinstance(receipt, mac_transport.MacCommandExited) or receipt.status != 0:
        return LeftoverCheckFailed("the leftover check answer could not be read")
    return parse_leftover_count(receipt.output)


def parse_leftover_count(output: str) -> LeftoverCheckResult:
    counts = [line.removeprefix("leftovers=").removesuffix("\r")
              for line in output.split("\n")[:-1] if line.startswith("leftovers=")]
    if len(counts) != 1:
        return LeftoverCheckFailed("the leftover check answer could not be read")
    count_text, = counts
    if not count_text.isascii() or not count_text.isdecimal():
        return LeftoverCheckFailed("the leftover check answer could not be read")
    try:
        count = int(count_text)
    except ValueError:
        return LeftoverCheckFailed("the leftover check answer could not be read")
    return LeftoversEnded() if count == 0 else LeftoversRemain(count)


def mac_mirror_selector_script(scope: MirrorScope, folder: RecordedOffloadCheckout | MacMirrorRoot, *,
                               include_open_files: bool) -> str:
    if isinstance(folder, RecordedOffloadCheckout):
        mirror = "[/]" + extended_regex_literal(str(folder.path)[1:])
        command_pattern = f"{mirror}([/'\"[:space:]]|$)"
        file_pattern = f"^n{mirror}(/|$)"
    else:
        root = folder.relative
        mirror = f"[{root[0]}]" + root[1:].replace(".", "[.]")
        if isinstance(scope, KnownRepository):
            mirror += "/" + extended_regex_literal(scope.name)
            command_pattern = f"{mirror}([/'\"[:space:]]|$)"
        else:
            command_pattern = f"{mirror}/"
        file_pattern = f"^n.*/{mirror}(/|$)"
    file_scope = "" if include_open_files else " -d cwd"
    return (
        f"mirror_command_pattern={shlex.quote(command_pattern)}\n"
        + f"mirror_file_pattern={shlex.quote(file_pattern)}\n"
        + r'''select_leftovers() {
    for tool in pgrep lsof id awk; do
        if ! command -v "$tool" >/dev/null; then
            printf 'the checkout scan requires %s\n' "$tool" >&2
            return 1
        fi
    done
    uid=$(id -u) || return 1
    if command_pids=$(pgrep -u "$uid" -f "$mirror_command_pattern"); then
        :
    else
        selector_result=$?
        [ "$selector_result" -eq 1 ] || return 1
    fi
'''
        # Skip host and port name lookups to keep the scan below one second.
        + f'    file_records=$(lsof -n -P -a -u "$uid"{file_scope} -Fpn) || return 1\n'
        + r'''\
    file_pids=$(printf '%s\n' "$file_records" | MAC_FILE_PATTERN="$mirror_file_pattern" awk '
        /^p/ { pid = substr($0, 2) }
        $0 ~ ENVIRON["MAC_FILE_PATTERN"] { print pid }
    ') || return 1
    printf '%s\n%s\n' "$command_pids" "$file_pids" | awk '/^[0-9]+$/ && !seen[$0]++ { print }'
}
'''
    )


@dataclass(frozen=True)
class RecordedOffloadCheckout:
    """The exact checkout to inspect before clearing a retained attempt."""
    path: Path


@dataclass(frozen=True)
class MissingSavedCheckout:
    """The saved checkout record is absent."""


def read_fixed_folder_record(record: SavedOffloadFolder) -> RecordedOffloadCheckout:
    """Read the exact folder that the recorded attempt held."""
    folder = Path(record.path.read_text().removesuffix("\n"))
    if not folder.is_absolute() or ".." in folder.parts or "\n" in str(folder):
        raise ValueError(f"{record.path}: the saved build folder is invalid")
    return RecordedOffloadCheckout(folder)


def fixed_folder_selector_script(checkout: Path, *, include_open_files: bool) -> str:
    """Use the platform of the host that runs the scan."""
    match HOST_PLATFORM:
        case "darwin":
            return mac_mirror_selector_script(KnownRepository(checkout.parent.name), RecordedOffloadCheckout(checkout),
                                              include_open_files=include_open_files)
        case "linux":
            from scripts.mac_test import checkout_processes

            source = str(Path(checkout_processes.__file__).resolve().parents[2])
            program = f"import sys; sys.path.insert(0, {source!r}); " + checkout_processes.checkout_selector_program(
                include_open_files=include_open_files)
            command = shlex.join([sys.executable, "-I", "-B", "-c", program, str(checkout)])
            return f"select_leftovers() {{\n    {command}\n}}\n"
        case platform:
            raise BlockingIOError(f"{checkout}: the clearance scan does not support {platform}")


def scan_fixed_folder_clearance(checkout: Path, *, timeout: float | None = None) -> LeftoverCheckResult:
    selector = fixed_folder_selector_script(checkout, include_open_files=True)
    if HOST_PLATFORM == "darwin":
        checks = ('select_leftovers || exit "$?"\n'
                  + 'if [ -n "$command_pids" ]; then printf "command-match\\n"; fi\n')
    else:
        checks = SELECT_LEFTOVERS + COUNT_LEFTOVERS
    result = capture_fixed_folder_scan(["sh", "-c", selector + "\n" + checks], timeout=timeout)
    if result.status or result.stderr:
        return LeftoverCheckFailed(result.stderr)
    if HOST_PLATFORM == "darwin":
        if mac_open_file_holders_remain(result.stdout):
            return LeftoversRemain(UnresolvedLeftoverCount())
        return LeftoversEnded()
    parsed = parse_leftover_check(result.stdout)
    return LeftoverCheckFailed("") if isinstance(parsed, LeftoverCheckFailed) else parsed


def check_fixed_folder_clearance(checkout: Path, *, timeout: float | None = None) -> None:
    """Check open files while the caller holds the folder and fence locks."""
    try:
        result = scan_fixed_folder_clearance(checkout, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise BlockingIOError(f"{checkout}: the clearance scan timed out") from error
    if not isinstance(result, LeftoversEnded):
        detail = result.reason.strip() if isinstance(result, LeftoverCheckFailed) else ""
        raise BlockingIOError(f"{checkout}: {detail or 'the checkout can still have work'}")


@contextmanager
def hold_saved_folder_names(record: SavedOffloadFolder) -> Generator[RecordedOffloadCheckout | MissingSavedCheckout]:
    """Hold the saved folder names through clearance and fence retirement."""
    try:
        folder = read_fixed_folder_record(record)
    except FileNotFoundError:
        with build_folders.hold_path_changes((record.path, record.path.with_suffix(".lock"))):
            if os.path.lexists(record.path):
                raise BlockingIOError(f"{record.path}: the saved build folder changed")
            yield MissingSavedCheckout()
        return
    with hold_fixed_folder_changes(folder.path, record.path):
        if read_fixed_folder_record(record) != folder:
            raise BlockingIOError(f"{record.path}: the saved build folder changed")
        yield folder


def clear_saved_folder(record: SavedOffloadFolder, folder: RecordedOffloadCheckout | MissingSavedCheckout, *,
                       timeout: float | None = None) -> None:
    """Clear a saved folder while the caller holds its prefix and fence."""
    if isinstance(folder, MissingSavedCheckout):
        return
    with build_folders.fixed_folder_cleanup_lease(folder.path, record.path) as lease:
        if read_fixed_folder_record(record) != folder:
            raise BlockingIOError(f"{record.path}: the saved build folder changed")
        if isinstance(lease, build_folders.HeldFixedFolderCleanup):
            if timeout is None:
                check_fixed_folder_clearance(folder.path)
            else:
                check_fixed_folder_clearance(folder.path, timeout=timeout)
            remove_run_temp(folder.path, record.path)
            lease.clear_keep()
            sync_folder(folder.path.parent)
        record.path.unlink(missing_ok=True)
        sync_folder(record.path.parent)


def clear_fixed_folder_record(record: SavedOffloadFolder) -> None:
    """Clear the keep file for a saved attempt after confirmed clearance."""
    with hold_saved_folder_names(record) as folder, retire_fixed_offload_fence(record.path.with_suffix(".lock")):
        clear_saved_folder(record, folder)
