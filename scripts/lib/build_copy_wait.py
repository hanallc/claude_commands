"""Start and finish the command of a numbered copy around a wait in a small shell (List 2710).

build_copies.py run replaces itself with build_copy_wait.sh. That shell runs this file two times:
"start" replaces itself with the command, and "finish" ends the child programs and releases the copy.

The shell runs the text of this file through a descriptor that is open before the wait.
So a change or a revert of the repository does not break a wait that runs.
For the same reason, finish uses only functions of other modules that existed before this file.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Never, TypedDict, cast

if TYPE_CHECKING:
    from scripts.lib.build_folders import FolderRelease

WAIT_SCRIPT = Path(__file__).with_name("build_copy_wait.sh") if "__file__" in globals() else Path()
# The shell carries this value from the run to the start and finish steps. The command does not get it.
WAIT_STATE = "BUILD_COPY_WAIT"


class SavedReference(TypedDict):
    repository: str
    toplevel: str
    git_dir: str
    common_dir: str
    device: int
    inode: int
    name: str


class SavedRelease(TypedDict):
    path: str
    root: str
    descriptor: int
    device: int
    inode: int
    repository: str
    machine: str
    commit: str


class WaitState(TypedDict):
    source_root: str
    shell_names: dict[str, str]
    ignored_signals: list[int]
    environment: dict[str, str]
    descriptors: list[int]
    held: list[int]
    release: SavedRelease
    publication_names: list[tuple[str, str]]
    references: list[SavedReference]


class TakeReferenceFailure(RuntimeError):
    """The private reference stays."""


@dataclass(frozen=True)
class TakeReference:
    """The private Git reference that keeps an imported commit until the take ends."""

    repository: Path
    toplevel: Path
    git_dir: Path
    common_dir: Path
    device: int
    inode: int
    name: str

    def saved(self) -> SavedReference:
        return {"repository": str(self.repository), "toplevel": str(self.toplevel), "git_dir": str(self.git_dir),
                "common_dir": str(self.common_dir), "device": self.device, "inode": self.inode, "name": self.name}


def remove_take_reference(reference: TakeReference) -> None:
    """Remove the private reference from the same Git store that got it."""
    from scripts.lib import build_folders, git_files

    repository = reference.repository
    names = build_folders.path_change_names((repository, reference.git_dir, reference.common_dir))
    with build_folders.hold_publication_names(names, wait=True, extend=True):
        current = git_files.at(repository)
        status = current.common_dir_status
        if ((current.toplevel, current.git_dir, current.common_dir)
                != (reference.toplevel, reference.git_dir, reference.common_dir)
                or (status.st_dev, status.st_ino) != (reference.device, reference.inode)):
            raise TakeReferenceFailure(f"{repository}: the Git store changed before private ref removal")
        with build_folders.checked_git_child(repository, (repository,), build_folders.held_build_folder_descriptors(),
                                             wait=True) as (child, descriptors):
            environment = dict(os.environ)
            if child is not None:
                environment.update({**child.environment(), "GIT_WORK_TREE": str(child.work_tree)})
            result = subprocess.run(["git", "-C", str(repository), "update-ref", "-d", reference.name],
                                    capture_output=True, text=True, pass_fds=descriptors, env=environment,
                                    timeout=build_folders.repository_git_timeout())
        if result.returncode:
            raise TakeReferenceFailure(f"git update-ref -d {reference.name} in {repository}: {result.stderr.strip()}")


@dataclass
class EndedCommand:
    """The command after the wait of the shell, in the form that the end of a build command reads."""

    pid: int
    status: int

    def wait(self) -> int:
        return self.status

    def kill(self) -> None:
        """End the command when Ctrl-C ended the wait first; the shell took the status of an ended command."""
        with suppress(ChildProcessError):
            if os.waitpid(self.pid, os.WNOHANG)[0] == 0:
                os.kill(self.pid, signal.SIGKILL)
                _ = os.waitpid(self.pid, 0)


def wait_in_shell(command: Sequence[str], *, environment: Mapping[str, str], descriptors: Sequence[int],
                  held: Sequence[int], release: FolderRelease, references: Sequence[TakeReference]) -> Never:
    """Replace this process with a small shell that starts the command and waits for it.

    `environment` holds the values that the command gets in addition to the present environment.
    `descriptors` are the locks that the command gets. `held` are the locks that stay for the wait.
    """
    from scripts.lib import build_folders
    from scripts.lib.descendants import adopt_descendants
    from scripts.lib.relaunch_command import WAIT_OPTION
    from scripts.lib.shell_environment import saved_shell_names

    if sys.platform != "darwin":
        _ = adopt_descendants()
    state: WaitState = {
        "source_root": str(Path(__file__).resolve().parents[2]),
        "shell_names": saved_shell_names(),
        "ignored_signals": [number for number in (signal.SIGINT, signal.SIGQUIT)
                            if signal.getsignal(number) == signal.SIG_IGN],
        "environment": dict(environment),
        "descriptors": list(descriptors),
        "held": list(dict.fromkeys(held)),
        "release": {"path": str(release.path), "root": str(release.root), "descriptor": release.descriptor,
                    "device": release.device, "inode": release.inode, "repository": release.repository,
                    "machine": release.machine, "commit": release.commit},
        "publication_names": [(str(name.root), str(name.path))
                              for name in build_folders.checkout_publication_names(release.path)],
        "references": [reference.saved() for reference in references],
    }
    with ExitStack() as opened:
        file = os.open(__file__, os.O_RDONLY)
        _ = opened.callback(os.close, file)
        errors = os.dup(2)
        _ = opened.callback(os.close, errors)
        for descriptor in (*state["held"], *state["descriptors"], file, errors):
            os.set_inheritable(descriptor, True)
        _ = sys.stdout.flush()
        os.execvpe("bash", ["bash", WAIT_OPTION, str(WAIT_SCRIPT), sys.executable, str(file), str(errors), "--", *command],
                   # Python selects its checkout by this entry. A start with -c would select the present directory.
                   {**os.environ, "VERIFY_PY_ENTRY": str(Path(__file__).with_name("build_copies.py")),
                    WAIT_STATE: json.dumps(state)})


def start(state: WaitState, command: Sequence[str]) -> Never:
    """Replace this process with the command, as a direct start from the run gives it."""
    from scripts.lib.shell_environment import keep_descriptors, restore_shell_names

    if sys.platform == "darwin":
        os.setsid()
    restore_shell_names(state["shell_names"])
    _ = os.environ.pop("VERIFY_PY_ENTRY", None)
    os.environ.update(state["environment"])
    os.chdir(state["release"]["path"])
    keep_descriptors(frozenset(state["descriptors"]))
    for number in (signal.SIGINT, signal.SIGQUIT):
        _ = signal.signal(number, signal.SIG_IGN if number in state["ignored_signals"] else signal.SIG_DFL)
    for number in (signal.SIGPIPE, signal.SIGXFSZ):  # Python ignores both.
        _ = signal.signal(number, signal.SIG_DFL)
    try:
        os.execvp(command[0], [*command])
    except OSError as error:
        raise OSError(error.errno, error.strerror, command[0]) from error


def remove_publication_locks(names: Sequence[tuple[str, str]]) -> None:
    """Remove the unused lock files of the names that this run held; a hold removes them at its end."""
    from scripts.lib import build_folders

    with suppress(build_folders.PublicationNameHeld), build_folders.hold_publication_names(
            [build_folders.PublicationName(Path(root), Path(path)) for root, path in names]):
        pass


def finish(state: WaitState, status: int, child: int) -> int:
    """End the command and its child programs, release the copy and return the exit status."""
    from scripts.lib import build_folders

    # A public name of this change would be absent after a revert.
    finish_command = cast(Callable[[EndedCommand], int], getattr(build_folders, "_finish_build_command"))
    status = finish_command(EndedCommand(child, status))
    saved = state["release"]
    release = build_folders.FolderRelease(
        Path(saved["path"]), Path(saved["root"]), saved["descriptor"], saved["device"], saved["inode"],
        repository=saved["repository"], machine=saved["machine"], commit=saved["commit"])
    with ExitStack() as steps:  # The last entry runs first.
        for entry in state["references"]:
            _ = steps.callback(remove_take_reference, TakeReference(
                Path(entry["repository"]), Path(entry["toplevel"]), Path(entry["git_dir"]), Path(entry["common_dir"]),
                entry["device"], entry["inode"], entry["name"]))
        _ = steps.callback(remove_publication_locks, state["publication_names"])
        for descriptor in state["held"]:
            if descriptor != release.descriptor:
                _ = steps.callback(os.close, descriptor)
        _ = steps.callback(build_folders.finish_folder_release, release)
    return status


def main(arguments: Sequence[str]) -> int:
    state = cast(WaitState, json.loads(os.environ.pop(WAIT_STATE)))
    sys.path.insert(0, state["source_root"])
    try:
        if arguments[0] == "start":
            start(state, arguments[1:])
        return finish(state, int(arguments[1]), int(arguments[2]))
    except (OSError, ValueError, TakeReferenceFailure, subprocess.SubprocessError) as error:
        print(f"copies: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))