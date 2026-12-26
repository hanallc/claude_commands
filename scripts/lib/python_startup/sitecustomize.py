"""Select one checkout for this process and preserve other startup hooks.

The hook also points the method compile of `dataclasses` at a shared code cache.
dataclasses compiles the generated methods of each class from source at import.
On 2026-11-14 that compile was 45-80% of the import CPU of the hot CLIs
(direct.assign 278 of 428 ms). The cache keeps the marshal code of each source
in /var/tmp/dataclass-code-<uid>/<cache tag>.
The tmp sweep lists entries for vetted manual removal after `dataclass_code_days` days without a read.
"""

from __future__ import annotations

import os
import stat
import sys
import time
from collections.abc import Callable, Sequence
from importlib.machinery import ModuleSpec, PathFinder
from importlib.util import module_from_spec
from types import CodeType, ModuleType

# A standalone hook must leave the scripts package for the selected checkout.
_proof_package = __package__
_proof_spec = __spec__ if isinstance(__spec__, ModuleSpec) else None
_proof_bytecode = sys.dont_write_bytecode
if not _proof_package:
    _startup_files = ModuleType(f"_devtools_startup_files_{id(globals())}")
    _startup_files.__path__ = [os.path.dirname(os.path.realpath(__file__))]
    sys.modules[_startup_files.__name__] = _startup_files
    __package__ = _startup_files.__name__
    __spec__ = ModuleSpec(f"{__package__}.sitecustomize", loader=None)
    sys.dont_write_bytecode = True
try:
    from . import runtime_test_proof
    checkout_root = runtime_test_proof.checkout_root
    gate_parent = runtime_test_proof.gate_parent
    UnverifiedGateParent = runtime_test_proof.UnverifiedGateParent
    GATE_PARENT_SOURCE_FD = runtime_test_proof.GATE_PARENT_SOURCE_FD
except Exception as error:
    if os.environ.get("DEVTOOLS_TEST_MESSAGE_GUARD"):
        raise SystemExit(f"Test startup failed: {error}") from error
    raise
finally:
    __package__, __spec__ = _proof_package, _proof_spec
    sys.dont_write_bytecode = _proof_bytecode

# Keep typing out of interpreter startup.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from typing import Literal, Protocol, overload
    from unittest import TestCase
    from unittest.suite import BaseTestSuite

    class _MessageGuard(Protocol):
        def install(self) -> None: ...
        def share_report(self) -> None: ...
        def check_failures(self) -> None: ...

    class _CheckoutStartupAttributes(Protocol):
        def __contains__(self, key: Literal["ready"], /) -> bool: ...
        @overload
        def pop(self, key: Literal["ready"], /) -> Callable[[], None]: ...
        @overload
        def pop(self, key: Literal["startup_search"], default: None, /) -> list[str] | None: ...
        def get(self, key: Literal["startup_search"], /) -> list[str] | None: ...
        def __setitem__(self, key: Literal["startup_search"], value: list[str], /) -> None: ...
        def setdefault(self, key: Literal["startup_hooks"], default: list[ModuleType], /) -> list[ModuleType]: ...


STARTUP_FILES = ("scripts/lib/py", "scripts/lib/package_root.py",
                 "scripts/lib/python_startup/sitecustomize.py", "scripts/lib/python_startup/runtime_test_proof.py",
                 "scripts/lib/python_startup/message_paths.py")
TEST_STARTUP_FILES = (*STARTUP_FILES, "scripts/lib/python_startup/message_guard_test_support.py")
TEST_RUNNER_FILES = (*TEST_STARTUP_FILES, "scripts/test_times/module_run.py", "scripts/lib/descendants.py",
                     "scripts/lib/conf_reads.py", "scripts/lib/conf_fixture.py", "scripts/lib/build_folders.py",
                     "scripts/lib/testing_marker.py", "scripts/lib/folder_publication.py",
                     "scripts/lib/build_folder_names.py",
                     "scripts/lib/copy_record.py", "scripts/lib/path_within.py", "scripts/lib/build_folder_lock.py", "scripts/lib/file_lock.py",
                     "scripts/lib/cargo_target_config.py", "scripts/lib/gate_state_paths.py",
                     "scripts/lib/removal_guard.py", "scripts/lib/atomic_file.py", "scripts/agents/staff_record.py",
                     "scripts/buildlog/repository.py", "scripts/buildlog/store.py", "scripts/production/staff.py",
                     "scripts/production/development_roles.py", "scripts/herdr/launch_records.py",
                     "scripts/production/production_names.py", "scripts/production/gate_modules.py",
                     "scripts/lib/boot_identity.py", "scripts/lib/process_start.py",
                     "scripts/lib/conf.py", "scripts/lib/git_files.py", "scripts/lib/testing_folders.py",
                     "scripts/lib/session_folder.py", "scripts/lib/showrunner_state.py", "scripts/lib/ssh_text.py",
                     "scripts/lib/unit_runs.py",
                     "config/build_folders.conf", "config/test_times.conf")
_SESSION_STARTUP = "session_python_startup"
_CGROUP_ROOT = "/sys/fs/cgroup"
# Each cgroup memory file and the scope property that keeps its limit.
_MEMORY_LIMITS = (("memory.max", "MemoryMax"), ("memory.high", "MemoryHigh"), ("memory.swap.max", "MemorySwapMax"))
_DIRECT_TEST_MAX_CASES = 1
MULTI_TEST_REFUSAL = (
    "More than one test. Run the affected gate.\n"
    + "~/.claude/scripts/lib/py ~/.claude/scripts/copies/copies.py run --repo <worktree> "
    + "--commit <sha> --item <item> -- ./scripts/lib/py scripts/production/gate.py --affected"
)
_TEST_RUN_FOLDER_ENV = "DEVTOOLS_TEST_RUN_FOLDER"
_LIVE_SESSIONS_ENV = "DEVTOOLS_TEST_LIVE_SESSIONS"
_LIVE_NOTES_ENV = "DEVTOOLS_TEST_LIVE_NOTES"
_DIRECT_LOCK_FOLDER = "direct-test"
_CACHE_TAG = b"Signature: 8a477f597d28d172789f06886806bc55\n"
_WATCHDOG_READY = b"ready\n"
DATACLASS_CODE_FILENAME = "<string>"
# dataclasses.py has no __future__ import, so its exec compiles with no flags.
DATACLASS_CODE_FLAGS = 0
# A read refreshes an entry's time once a day, so the prune age counts in days.
DATACLASS_CODE_TOUCH_SECONDS = 86400
_dataclass_code_folder: list[str] = []


def inherited_paths(value: str) -> list[str]:
    """Keep generic paths and remove checkout roots and startup directories."""
    return [entry for entry in value.split(os.pathsep) if value
            and not os.path.isdir(os.path.join(entry or os.curdir, "scripts"))
            and not entry.rstrip(os.sep).endswith(os.sep + "lib/python_startup")]


def startup_pythonpath(inherited: str) -> str:
    """Keep general Python paths and put this startup hook first."""
    # Older copies skip paths that end in lib/python_startup.
    library = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    other_paths = (entry for entry in inherited_paths(inherited) if not _session_startup(entry))
    hook = os.path.join(library, _SESSION_STARTUP)
    if os.environ.get("DEVTOOLS_TEST_MESSAGE_GUARD") and not os.path.isdir(hook):
        hook = os.path.dirname(os.path.realpath(__file__))
    return os.pathsep.join((hook, *other_paths))


def startup_environment(base: Mapping[str, str] | None = None, *, inherit: bool = True) -> dict[str, str]:
    """Return base, or os.environ, with this startup hook first in PYTHONPATH.

    With inherit, the general paths of os.environ's PYTHONPATH follow the hook.
    Without it, the hook is the only entry.
    """
    environment = dict(os.environ if base is None else base)
    environment["PYTHONPATH"] = startup_pythonpath(os.environ.get("PYTHONPATH", "") if inherit else "")
    return environment


def _session_startup(entry: str) -> bool:
    return entry.rstrip(os.sep).endswith(os.sep + "lib" + os.sep + _SESSION_STARTUP)


def _selection_inputs(paths: list[str]) -> tuple[tuple[str, ...], str, bool, str]:
    try:
        directory = os.getcwd()
    except OSError:
        directory = ""
    return tuple(paths), os.environ.get("PYTHONPATH", ""), "PYTHONPATH" in os.environ, directory


def select_checkout(arguments: list[str]) -> str:
    """Select the script checkout, working checkout, or helper checkout once."""
    state = sys.modules.setdefault("_devtools_checkout", ModuleType("_devtools_checkout"))
    if not hasattr(state, "__path__"):
        state.__path__ = []
    selected = next(iter(state.__path__), "")
    if selected and state.__dict__.get("completed_selection") == (selected, _selection_inputs(sys.path)):
        return selected
    if not selected:
        entry = os.environ.pop("VERIFY_PY_ENTRY", "")
        script = entry or (arguments[0] if arguments else "")
        shim_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))))
        if os.environ.get("VERIFY_SCRIPT_PIN") == shim_root:
            selected = shim_root
        elif script not in {"", "-", "-c", "-m"}:
            selected = checkout_root(os.path.dirname(os.path.abspath(script)))
        if not entry:
            selected = selected or checkout_root(os.getcwd())
        selected = selected or shim_root
        state.__path__ = [selected]
    inherited = os.environ.get("PYTHONPATH", "")
    if os.environ.get("DEVTOOLS_TEST_MESSAGE_GUARD"):
        os.environ["PYTHONPATH"] = startup_pythonpath(inherited)
    elif paths := inherited_paths(inherited):
        os.environ["PYTHONPATH"] = os.pathsep.join(paths)
    else:
        _ = os.environ.pop("PYTHONPATH", None)
    # Keep the entry script's folder before package imports.
    paths = [entry for entry in sys.path
             if os.path.realpath(entry) == selected
             or (not os.path.isdir(os.path.join(entry or os.curdir, "scripts"))
                 and not entry.rstrip(os.sep).endswith(os.sep + "lib/python_startup")
                 and not _session_startup(entry))]
    if not any(os.path.realpath(entry) == selected for entry in paths):
        script_folder = os.path.dirname(os.path.abspath(arguments[0])) if arguments else ""
        position = int(bool(paths) and os.path.realpath(paths[0]) == script_folder and not getattr(sys.flags, "safe_path", False))
        paths.insert(position, selected)
    sys.path[:] = paths
    state.__dict__["completed_selection"] = (selected, _selection_inputs(sys.path))
    return selected


DATACLASS_CODE_ROOT_ENV = "CLAUDE_DATACLASS_CODE_ROOT"


def dataclass_code_root() -> str:
    """Return this user's dataclass code cache root, or a fixture's private root."""
    return os.environ.get(DATACLASS_CODE_ROOT_ENV) or f"/var/tmp/dataclass-code-{os.getuid()}"


def dataclass_code_usable(root: str, uid: int) -> bool:
    return _private_directory(root, uid)


def _private_directory(root: str, uid: int) -> bool:
    """Check that only this user can open the directory."""
    try:
        status = os.lstat(root)
    except OSError:
        return False
    return stat.S_ISDIR(status.st_mode) and status.st_uid == uid and not status.st_mode & 0o077


def dataclass_code_folder(root: str) -> str:
    """Make the cache folder of this Python under root; return "" when the cache stays off."""
    try:
        os.mkdir(root, 0o700)
    except OSError:
        pass
    if not _private_directory(root, os.getuid()):
        return ""
    folder = os.path.join(root, sys.implementation.cache_tag)
    try:
        os.mkdir(folder, 0o700)
    except FileExistsError:
        pass
    except OSError:
        return ""
    return folder


def dataclass_code(source: str, folder: str) -> CodeType:
    """Return the code that the dataclasses exec compiles from source, from folder when it holds it.

    A missing, truncated or corrupt entry compiles again and replaces the file.
    """
    import hashlib
    import marshal

    key = hashlib.sha1(f"{DATACLASS_CODE_FLAGS} {sys.flags.optimize}\n{source}".encode()).hexdigest()
    path = os.path.join(folder, key)
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        descriptor = -1
    if descriptor >= 0:
        try:
            status = os.fstat(descriptor)
            data = os.read(descriptor, status.st_size)
        except OSError:
            status, data = None, b""
        finally:
            os.close(descriptor)
        try:
            cached: object = marshal.loads(data)  # pyright: ignore[reportAny]
        except (EOFError, ValueError, TypeError):
            cached = None
        if isinstance(cached, CodeType):
            if status is not None and status.st_mtime < time.time() - DATACLASS_CODE_TOUCH_SECONDS:
                try:
                    os.utime(path)
                except OSError:
                    pass
            return cached
    code = compile(source, DATACLASS_CODE_FILENAME, "exec", DATACLASS_CODE_FLAGS, dont_inherit=True)
    partial = f"{path}.{os.getpid()}"
    try:
        descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            _ = os.write(descriptor, marshal.dumps(code))
        finally:
            os.close(descriptor)
        os.replace(partial, path)
    except OSError:
        try:
            os.unlink(partial)
        except OSError:
            pass
    return code


def dataclass_exec(source: str, globals_: dict[str, object], locals_: dict[str, object]) -> None:
    """Run the generated method source of dataclasses with code from the shared cache."""
    if not _dataclass_code_folder:
        _dataclass_code_folder.append(dataclass_code_folder(dataclass_code_root()))
    folder = _dataclass_code_folder[0]
    code = (dataclass_code(source, folder) if folder
            else compile(source, DATACLASS_CODE_FILENAME, "exec", DATACLASS_CODE_FLAGS, dont_inherit=True))
    exec(code, globals_, locals_)


class DataclassCodeFinder:
    """Set `exec` in `dataclasses` to dataclass_exec when a process first imports it."""

    def find_spec(self, name: str, path: Sequence[str] | None, target: ModuleType | None = None, /) -> ModuleSpec | None:
        if name != "dataclasses":
            return None
        sys.meta_path.remove(self)
        spec = PathFinder.find_spec(name, path, target)
        loader = spec.loader if spec is not None else None
        if spec is None or loader is None:
            return spec
        load = loader.exec_module

        def exec_module(module: ModuleType) -> None:
            load(module)
            module.__dict__["exec"] = dataclass_exec

        vars(loader)["exec_module"] = exec_module
        return spec


def start_process(arguments: list[str]) -> str:
    """Select the checkout and register the direct test boundary."""
    selected = select_checkout(arguments)
    if (os.environ.get("CLAUDE_DISABLE_DATACLASS_CODE_CACHE") != "1"
            and "dataclasses" not in sys.modules
            and not any(type(finder).__name__ == DataclassCodeFinder.__name__ for finder in sys.meta_path)):
        sys.meta_path.insert(0, DataclassCodeFinder())
    if os.environ.get("DEVTOOLS_TEST_MESSAGE_GUARD"):
        _name_live_folders()
        _message_guard().install()
    _install_unittest_boundary()
    return selected


def _gate_cases(test: TestCase | BaseTestSuite) -> Iterator[TestCase]:
    from pathlib import Path
    from unittest import FunctionTestCase, TestCase

    def cases(selection: TestCase | BaseTestSuite | None) -> Iterator[TestCase]:
        if isinstance(selection, TestCase):
            yield selection
        elif selection is not None:
            for child in selection:
                yield from cases(child)

    repo = Path(sys.modules["_devtools_checkout"].__path__[0]).resolve()
    discovered: set[Path] | None = None
    for case in cases(test):
        owner = vars(case).get("_testFunc") if isinstance(case, FunctionTestCase) else type(case)
        name = getattr(owner, "__module__", None)
        module = sys.modules.get(name) if isinstance(name, str) else None
        filename = getattr(module, "__file__", None)
        if not isinstance(filename, str):
            continue
        source = Path(filename).resolve()
        if not source.name.startswith("test_") or not source.is_relative_to(repo / "scripts"):
            continue
        if discovered is None:
            from scripts.production.gate_modules import discover_test_modules

            discovered = {path.resolve() for _, path in discover_test_modules(repo)}
        if source in discovered:
            yield case


def _refuse_tests() -> None:
    print(MULTI_TEST_REFUSAL, file=sys.stderr, flush=True)
    raise SystemExit(1)


def _is_agent(pid: int) -> bool:
    with open(f"/proc/{pid}/comm", "rb") as source:
        return source.read().rstrip() in {b"codex", b"claude"}


def _agent_command() -> str | None:
    """Identify the child that the agent started for this command."""
    if sys.platform != "linux":
        return None
    from scripts.lib.boot_identity import boot_identity
    from scripts.lib.process_start import read_process_parent

    pid = os.getpid()
    while pid > 1:
        link = read_process_parent(pid)
        if link.parent <= 1:
            break
        if _is_agent(link.parent):
            return f"{boot_identity()} {pid} {link.start_ticks}"
        pid = link.parent
    return None


def _record_command(descriptor: int, command: str) -> None:
    """Keep all live commands because two shells can alternate tests."""
    from scripts.lib.process_start import read_process_parent

    records = os.pread(descriptor, os.fstat(descriptor).st_size, 0).decode("ascii").splitlines()
    if command in records:
        _refuse_tests()
    active = [command]
    for record in records:
        boot, pid, start = record.split()
        if command.startswith(boot + " "):
            try:
                if read_process_parent(int(pid)).start_ticks == int(start):
                    active.append(record)
            except ProcessLookupError:
                continue
    data = ("\n".join(active) + "\n").encode("ascii")
    if os.pwrite(descriptor, data, 0) != len(data):
        raise OSError("could not record the direct test command")
    os.ftruncate(descriptor, len(data))


def _direct_lock_folder() -> str:
    """The lock folder in the folder of the calling session, else in the TMPDIR of the caller.

    The cleanup of ended session folders removes the lock with the session folder.
    """
    caller = _calling_agent()
    root, session = os.environ.get(_LIVE_SESSIONS_ENV, ""), caller.partition(":")[2]
    if root and session:
        from pathlib import Path

        try:
            from scripts.lib.session_folder import folder_for
        except ImportError:
            # A test fixture can hold only the startup files.
            pass
        else:
            folder = folder_for(Path(root), session)
            if folder is not None:
                return str(folder / _DIRECT_LOCK_FOLDER)
    name = "-".join(filter(None, (_DIRECT_LOCK_FOLDER, caller.replace(":", "-"))))
    return os.path.join(os.environ.get("TMPDIR") or "/tmp", name)


def _mark_lock_folder(root: str) -> None:
    """Write the cache tag. Without it, the cleanup keeps the session folder because of the lock file."""
    descriptor = os.open(os.path.join(root, "CACHEDIR.TAG"), os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        _ = os.write(descriptor, _CACHE_TAG)
    finally:
        os.close(descriptor)


def _claim_direct_test(root: str) -> int:
    """Hold the one lock of the calling session until this process ends."""
    import fcntl

    os.makedirs(root, mode=0o700, exist_ok=True)
    if not _private_directory(root, os.getuid()):
        raise ValueError(f"{root} is not a private directory")
    path = os.path.join(root, "lock")
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError(f"{path} is not a private lock file")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _refuse_tests()
        _mark_lock_folder(root)
        command = _agent_command()
        if command is not None:
            _record_command(descriptor, command)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _unittest_boundary(module: ModuleType) -> None:
    """Start the limit at load and check the selection before tests run."""
    from _thread import allocate_lock
    from functools import wraps
    from typing import cast
    from unittest import TestCase, TestLoader, TestProgram, TestSuite, TextTestResult, TextTestRunner
    from unittest.suite import BaseTestSuite

    if module.__dict__.get("_devtools_test_boundary"):
        return
    module.__dict__["_devtools_test_boundary"] = True
    lock = allocate_lock()
    started = False
    enforce_case_count = False
    direct_folder: str | None = None
    lock_folder = ""
    caller_lock: int | None = None
    ran_case = False

    def reset_after_fork() -> None:
        nonlocal lock, started, enforce_case_count, direct_folder
        nonlocal caller_lock, ran_case
        if caller_lock is not None:
            os.close(caller_lock)
            caller_lock = None
        ran_case = False
        lock = allocate_lock()
        started = False
        enforce_case_count = False
        direct_folder = None

    if hasattr(os, "register_at_fork"):
        os.register_at_fork(after_in_child=reset_after_fork)

    def begin() -> None:
        nonlocal started, enforce_case_count, direct_folder, lock_folder
        if not started:
            with lock:
                if not started:
                    _prepare_test_process()
                    has_runtime_limit = runtime_test_proof.within_test_limit()
                    enforce_case_count = not has_runtime_limit and not _has_inherited_test_folder()
                    if enforce_case_count:
                        # The test run gets its own TMPDIR below.
                        lock_folder = _direct_lock_folder()
                    if not has_runtime_limit:
                        direct_folder = _begin_direct_test()
                    _message_guard().share_report()
                    started = True

    def check(test: TestCase | BaseTestSuite, *, entering: bool = False) -> None:
        nonlocal direct_folder, caller_lock, ran_case
        begin()
        if enforce_case_count:
            with lock:
                if caller_lock is None:
                    try:
                        caller_lock = _claim_direct_test(lock_folder)
                    except (ImportError, OSError, ValueError) as error:
                        print(f"direct test: {error}", file=sys.stderr, flush=True)
                        raise SystemExit(1) from None
                if entering or ran_case or test.countTestCases() > _DIRECT_TEST_MAX_CASES:
                    cases = _gate_cases(test)
                    if next(cases, None) is not None:
                        if ran_case or next(cases, None) is not None:
                            _refuse_tests()
                        if entering:
                            ran_case = True
        folder = direct_folder
        if folder is not None:
            os.environ[_TEST_RUN_FOLDER_ENV] = folder
            direct_folder = None

    def wrap_load(method: Callable[..., object]) -> None:
        @wraps(method)
        def load(*args: object, **kwargs: object) -> object:
            begin()
            return method(*args, **kwargs)

        setattr(TestLoader, method.__name__, load)

    for method in (TestLoader.discover, TestLoader.loadTestsFromModule, TestLoader.loadTestsFromName,
                   TestLoader.loadTestsFromNames, TestLoader.loadTestsFromTestCase):
        wrap_load(method)

    run_program = TestProgram.runTests
    run_text = TextTestRunner.run

    @wraps(run_program)
    def run_tests(program: TestProgram, /) -> None:
        attributes: dict[str, object] = vars(program)
        check(cast(TestCase | BaseTestSuite, attributes["test"]))
        run_program(program)

    @wraps(run_text)
    def run_text_tests(runner: TextTestRunner, /, test: TestCase | TestSuite) -> TextTestResult:
        check(test)
        return run_text(runner, test)

    setattr(TestProgram, "runTests", run_tests)
    setattr(TextTestRunner, "run", run_text_tests)

    def wrap(owner: type[object], method: Callable[..., object]) -> None:
        @wraps(method)
        def run(test: TestCase | BaseTestSuite, /, *args: object, **kwargs: object) -> object:
            check(test, entering=owner is TestCase)
            guard = _message_guard()
            guard.share_report()
            if owner is TestCase and isinstance(test, TestCase):
                test.addCleanup(guard.check_failures)
            result = method(test, *args, **kwargs)
            if isinstance(test, BaseTestSuite):
                # The last class and module cleanups run after the last case cleanup.
                guard.check_failures()
            return result

        setattr(owner, method.__name__, run)

    create_case = cast(Callable[..., None], TestCase.__init__)
    guarded = False

    @wraps(create_case)
    def create(case: TestCase, /, *args: object, **kwargs: object) -> None:
        # A script can call a test method or a fixture without a test runner.
        # Only the first case can start the guard. A later case or subtest can have a private environment.
        nonlocal guarded
        if not guarded:
            guarded = True
            if "DEVTOOLS_TEST_MESSAGE_GUARD" not in os.environ:
                _guard_live_files()
        create_case(case, *args, **kwargs)

    setattr(TestCase, "__init__", create)

    for owner, methods in (
        (BaseTestSuite, (BaseTestSuite.run, BaseTestSuite.debug)),
        (TestSuite, (TestSuite.run, TestSuite.debug)),
        (TestCase, (TestCase.run, TestCase.debug)),
    ):
        for method in methods:
            wrap(owner, method)


class UnittestBoundary:
    """Install the test boundary when Python imports unittest."""

    def find_spec(self, name: str, path: Sequence[str] | None, target: ModuleType | None = None, /) -> ModuleSpec | None:
        if name != "unittest":
            return None
        spec = PathFinder.find_spec(name, path, target)
        loader = spec.loader if spec is not None else None
        if loader is not None:
            load = loader.exec_module

            def exec_module(module: ModuleType) -> None:
                sys.meta_path.remove(self)
                load(module)
                _unittest_boundary(module)

            vars(loader)["exec_module"] = exec_module
        return spec


def _install_unittest_boundary() -> None:
    state = sys.modules["_devtools_checkout"]
    if state.__dict__.get("unittest_boundary"):
        return
    state.__dict__["unittest_boundary"] = True
    if "unittest" in sys.modules:
        _unittest_boundary(sys.modules["unittest"])
    else:
        sys.meta_path.insert(0, UnittestBoundary())


def _has_inherited_test_folder() -> bool:
    """Check the lease of the test folder that the caller gave this process."""
    folder = os.environ.get(_TEST_RUN_FOLDER_ENV)
    if not folder:
        return False

    from pathlib import Path

    path = Path(folder)
    if not path.is_absolute() or path.parent.name != "test-runs":
        return False
    try:
        from scripts.lib.build_folders import inherited_test_run_folder

        return inherited_test_run_folder(path)
    except (ImportError, OSError, ValueError):
        return False


def _message_guard() -> _MessageGuard:
    # A child can select a partial checkout. Load the guard beside this hook.
    from importlib import import_module

    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        module = sys.modules.get("_devtools_active_guard")
        if module is None:
            try:
                module = import_module("scripts.lib.python_startup.message_guard_test_support")
            except ModuleNotFoundError:
                module = import_module(f"{runtime_test_proof.__package__}.message_guard_test_support")
        if TYPE_CHECKING:
            from typing import cast

            return cast("_MessageGuard", cast(object, module))
        else:
            return module
    finally:
        sys.dont_write_bytecode = previous


def _name_live_folders() -> None:
    """Give the write guard the configured session root and account notes, before a test selects private folders."""
    wanted = [(name, file, key) for name, file, key in (
        (_LIVE_SESSIONS_ENV, "build_folders.conf", "roots.session"),
        (_LIVE_NOTES_ENV, "accounts.conf", "notes_directory")) if not os.environ.get(name)]
    if not wanted:
        return
    try:
        from scripts.lib import conf
    except ModuleNotFoundError:
        # A test fixture can hold only the startup files.
        return
    from contextlib import nullcontext
    from pathlib import Path
    from pwd import getpwuid

    recorder = sys.modules.get("scripts.lib.conf_reads")
    for name, file, key in wanted:
        settings = Path(__file__).resolve().parents[3] / "config" / file
        if not settings.is_file():
            continue
        try:
            with getattr(recorder, "without_recording", nullcontext)():
                root = conf.read(settings).text(key)
        except (OSError, conf.Unusable, ValueError) as error:
            print(f"test write guard: {error}", file=sys.stderr, flush=True)
            raise SystemExit(1) from None
        if root.startswith("~/"):
            root = os.path.join(getpwuid(os.getuid()).pw_dir, root[2:])
        os.environ[name] = os.path.realpath(root)


def _guard_live_files() -> None:
    _name_live_folders()
    _message_guard().install()
    os.environ["DEVTOOLS_TEST_MESSAGE_GUARD"] = "1"
    os.environ["PYTHONPATH"] = startup_pythonpath(os.environ.get("PYTHONPATH", ""))


def _prepare_test_process() -> None:
    _guard_live_files()
    # Clear the inherited registry pin so tests can select their own configuration.
    _ = os.environ.pop("MODELS_CONFIG_FILE", None)
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"


def _begin_direct_test() -> str | None:
    """Start the limit of a direct test run; return the test folder that children get after the selection check."""
    # The session hook of another checkout selects that checkout in a test child whose folder
    # is outside every checkout. Children keep this checkout's hook, and so import this checkout.
    inherited = os.environ.get("PYTHONPATH")
    if inherited:
        os.environ["PYTHONPATH"] = startup_pythonpath(inherited)
    from contextlib import AbstractContextManager, nullcontext
    from pathlib import Path
    from typing import cast

    linux = sys.platform == "linux"
    # An older checkout can predate the private test folder.
    checkout = Path(sys.modules["_devtools_checkout"].__path__[0])
    has_test_folder = (checkout / "scripts/lib/testing_folders.py").is_file()
    if not (linux or has_test_folder):
        return None
    # A test fixture can hold only the startup files, with no configuration reader.
    if not (checkout / "scripts/lib/conf.py").is_file():
        return None

    from scripts.lib import conf

    # Older checkouts may lack the recorder or this API.
    recorder = sys.modules.get("scripts.lib.conf_reads")
    without_recording = cast(Callable[[], AbstractContextManager[None]],
                             getattr(recorder, "without_recording", nullcontext))

    try:
        with without_recording():
            if linux:
                settings = conf.read("test_times")

                def direct_limit(key: str) -> int:
                    limit = settings.origin(key, conf.positive_whole)
                    if not isinstance(limit, conf.UnavailableValue):
                        return limit.value
                    # The enforcing hook can come from a newer checkout than the test.
                    template = Path(__file__).resolve().parents[3] / "config/test_times.conf"
                    return conf.read(template).value(key, conf.positive_whole)

                seconds = direct_limit("direct_test.time_limit_seconds")
                if _user_test_manager_available():
                    _adopt_direct_test_scope(seconds, direct_limit("direct_test.memory_limit_mib") * 1_048_576)
                else:
                    _start_direct_test_watchdog(seconds)
            if has_test_folder:
                from scripts.lib.testing_folders import start_test_run

                start_test_run()
                # Pass the folder to children after the selection passes the limit.
                return os.environ.pop(_TEST_RUN_FOLDER_ENV, None)
    except (OSError, conf.Unusable, ValueError) as error:
        print(f"direct test: {error}", file=sys.stderr, flush=True)
        raise SystemExit(1) from None
    return None


def _user_test_manager_available() -> bool:
    """Check for a user systemd manager without starting one.

    Only a proven absence returns False: no user bus, a bus socket path that does not exist,
    or a bus where no process owns the systemd name. Any other failed check raises
    ValueError or OSError.
    """
    import re
    import subprocess

    address = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if address is None and not runtime:
        return False
    if address is None:
        socket = os.path.join(runtime, "bus")
    else:
        local = re.fullmatch(r"unix:path=([^,;]+)", address)
        socket = local[1] if local else ""
    if socket:
        try:
            _ = os.stat(socket)
        except FileNotFoundError:
            return False
    result = subprocess.run(
        ["busctl", "--user", "--timeout=5s", "call", "org.freedesktop.DBus", "/org/freedesktop/DBus",
         "org.freedesktop.DBus", "NameHasOwner", "s", runtime_test_proof.SYSTEMD_SERVICE],
        capture_output=True, text=True, check=False)
    answer = result.stdout.strip()
    if result.returncode or answer not in ("b true", "b false"):
        raise ValueError("could not check the user systemd manager: "
                         + (result.stderr.strip() or f"busctl exited {result.returncode}"))
    return answer == "b true"


def _direct_test_limit_line(seconds: int) -> str:
    return (f"stopped at the {seconds}-second direct test limit. "
            "Run longer tests with copies.py run and gate.py --affected --module.")


def _direct_test_work() -> str:
    script = sys.argv[0] if sys.argv else ""
    arguments = sys.argv[1:]
    if script.endswith(".py") and os.path.basename(script) != "__main__.py":
        arguments.insert(0, script)
    work = " ".join(["direct test", *arguments])[:1000]
    return "".join(character if character.isprintable() else "?" for character in work)


def _record_direct_test_stop(seconds: int, work: str) -> None:
    try:
        from pathlib import Path

        checkout = Path(__file__).resolve().parents[3]
        # A fixture can contain only the startup files.
        if not (checkout / "scripts/lib/limit_stops.py").is_file():
            return
        sys.path.insert(0, str(checkout))
        try:
            from scripts.lib import limit_stops

            limit_stops.record(limit_stops.ConfigLimit("test_times", "direct_test.time_limit_seconds"), seconds, work)
        finally:
            _ = sys.path.pop(0)
    except Exception as error:
        from contextlib import suppress

        with suppress(OSError, ValueError):
            print(f"limit stop not recorded: {work}: {error}", file=sys.stderr)


def _start_direct_test_watchdog(seconds: int) -> None:
    """Bound a direct test with a watchdog process when no user systemd manager runs.

    The test starts only after the watchdog reports that it is ready.
    The watchdog stops only this process.
    """
    descriptor = os.pidfd_open(os.getpid())
    ready_read, ready_write = os.pipe()
    try:
        _ = os.posix_spawn(
            sys.executable, [sys.executable, "-ISB", os.path.realpath(__file__), "watchdog", str(seconds), _direct_test_work()],
            os.environ,
            file_actions=[(os.POSIX_SPAWN_DUP2, descriptor, 0), (os.POSIX_SPAWN_DUP2, ready_write, 1)],
            setsid=True)
        os.close(ready_write)
        ready_write = -1
        answer = os.read(ready_read, len(_WATCHDOG_READY))
    finally:
        for opened in (descriptor, ready_read, ready_write):
            if opened >= 0:
                os.close(opened)
    if answer != _WATCHDOG_READY:
        raise ValueError("the direct test watchdog did not start")


def _watch_direct_test(seconds: int, work: str) -> None:
    """Stop the test at its deadline. Standard input is the test's pidfd; standard output takes the ready report."""
    import select
    import signal
    from contextlib import suppress

    # Close the descriptors that the watchdog inherits from the test, so it holds no build folder lock of the test.
    os.closerange(3, os.sysconf("SC_OPEN_MAX"))
    _ = os.write(1, _WATCHDOG_READY)
    os.close(1)
    readable, _, _ = select.select([0], [], [], seconds)
    if not readable:
        with suppress(ProcessLookupError):
            signal.pidfd_send_signal(0, signal.SIGKILL)
            _record_direct_test_stop(seconds, work)
        print(_direct_test_limit_line(seconds), file=sys.stderr, flush=True)


def _start_transient_unit(unit: str, properties: Sequence[Sequence[str]], descriptors: tuple[int, ...]) -> None:
    import subprocess

    command = ["busctl", "--user", "--", "call", runtime_test_proof.SYSTEMD_SERVICE, "/org/freedesktop/systemd1",
               runtime_test_proof.SYSTEMD_SERVICE + ".Manager",
               "StartTransientUnit", "ssa(sv)a(sa(sv))", unit, "fail", str(len(properties)),
               *(field for property_fields in properties for field in property_fields), "0"]
    result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            pass_fds=descriptors, check=False)
    if result.returncode:
        raise ValueError(f"systemd could not start {unit}")


def _calling_agent() -> str:
    """Address the agent session that started this process."""
    if thread := os.environ.get("CODEX_THREAD_ID"):
        return f"codex:{thread}"
    if session := os.environ.get("CLAUDE_CODE_SESSION_ID"):
        return f"session:{session}"
    return ""


def _adopt_direct_test_scope(seconds: int, memory_max_bytes: int) -> None:
    """Move this process into a deadline scope at the first unittest call.

    Known limit: a child that started before this call stays outside the scope.
    The deadline does not stop that child.
    """
    from contextlib import ExitStack
    from secrets import token_hex

    pid = os.getpid()
    token = token_hex(16)
    unit = runtime_test_proof.direct_test_scope(token, _calling_agent())
    arguments = [sys.executable, "-ISB", os.path.realpath(__file__), str(pid), str(seconds), str(memory_max_bytes),
                 unit, _direct_test_work()]
    environment = [f"{key}={os.environ.get(key, '')}" for key in ("XDG_STATE_HOME", _TEST_RUN_FOLDER_ENV)]
    if "HOME" in os.environ:
        environment.append(f"HOME={os.environ['HOME']}")
    reader, writer = os.pipe()
    with os.fdopen(reader, encoding="utf-8") as ready, ExitStack() as close:
        _ = close.callback(os.close, writer)
        descriptor = os.pidfd_open(pid)
        _ = close.callback(os.close, descriptor)
        errors = os.dup(2)
        _ = close.callback(os.close, errors)
        _start_transient_unit(f"{runtime_test_proof.DIRECT_TEST_UNIT_PREFIX}{token}.service", (
            ("Type", "s", "exec"),
            ("CollectMode", "s", "inactive-or-failed"),
            ("Environment", "as", str(len(environment)), *environment),
            ("ExecStartEx", "a(sasas)", "1", sys.executable, str(len(arguments)), *arguments, "1", "no-env-expand"),
            ("StandardInputFileDescriptor", "h", str(descriptor)),
            ("StandardOutputFileDescriptor", "h", str(writer)),
            ("StandardErrorFileDescriptor", "h", str(errors)),
        ), (descriptor, writer, errors))
        close.close()
        scope = ready.readline().strip()
    if not scope or scope != runtime_test_proof.direct_test_unit(runtime_test_proof.process_cgroup(pid)):
        raise ValueError("systemd did not place the process in a direct test scope")


def _settle_direct_test_scope(unit: str) -> bool:
    """Stop any descendants, read the result and clear a failed scope.

    The stop comes first: a scope that systemd still kills at its limit becomes failed only at the end of that stop.
    """
    import subprocess

    _ = subprocess.run(["systemctl", "--user", "stop", "--", unit],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    show = subprocess.run(["systemctl", "--user", "show", "--property=Result,ActiveState", "--", unit],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=False)
    state = show.stdout.splitlines()
    if "ActiveState=failed" in state:
        _ = subprocess.run(["systemctl", "--user", "reset-failed", "--", unit],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    return "Result=timeout" in state


def _scope_memory_limits(cgroup: str, memory_max_bytes: int) -> list[tuple[str, str, str]]:
    """Apply the configured maximum and keep stricter limits below the nearest slice.

    The test scope leaves those cgroups, so it takes their limits. The slice and its parents stay above the scope.
    """
    parts = [part for part in cgroup.split("/") if part]
    below = next((index + 1 for index in range(len(parts) - 1, -1, -1) if parts[index].endswith(".slice")), 0)
    lowest = {"memory.max": memory_max_bytes}
    for depth in range(below + 1, len(parts) + 1):
        folder = os.path.join(_CGROUP_ROOT, *parts[:depth])
        for name, _ in _MEMORY_LIMITS:
            try:
                with open(os.path.join(folder, name), encoding="utf-8") as limit:
                    value = limit.read().strip()
            except FileNotFoundError:
                continue
            if value != "max":
                lowest[name] = min(int(value), lowest.get(name, int(value)))
    return [(prop, "t", str(lowest[name])) for name, prop in _MEMORY_LIMITS if name in lowest]


def _observe_direct_test(pid: int, seconds: int, memory_max_bytes: int, unit: str, work: str) -> None:
    """Set the scope limit and report an expired limit after the test exits."""
    import select
    import signal
    import subprocess

    cgroup = runtime_test_proof.process_cgroup(pid)
    slice_name = next((part for part in reversed(cgroup.split("/")) if part.endswith(".slice")), "app.slice")
    # The manager passes the main process pidfd as the observer's standard input.
    descriptor = os.dup(0)
    try:
        _start_transient_unit(unit, (
            ("PIDFDs", "ah", "1", str(descriptor)),
            ("Slice", "s", slice_name),
            ("RuntimeMaxUSec", "t", str(seconds * 1_000_000)),
            ("KillSignal", "i", str(signal.SIGKILL.value)),
            *_scope_memory_limits(cgroup, memory_max_bytes),
        ), (descriptor,))
        _ = subprocess.run(["systemctl", "--user", "start", "--", unit], check=True)
        print(unit, flush=True)
        _ = select.select([descriptor], [], [])
        if _settle_direct_test_scope(unit):
            _record_direct_test_stop(seconds, work)
            print(_direct_test_limit_line(seconds), file=sys.stderr, flush=True)
    finally:
        os.close(descriptor)


def after_startup(callback: Callable[[], None]) -> None:
    """Start an observer after the outer startup hook finishes."""
    sys.modules["_devtools_checkout"].__dict__["ready"] = callback


def finish_startup(filename: str, arguments: list[str]) -> None:
    """Finish path selection before Python adds its automatic search directory."""
    hook = sys.modules.get("sitecustomize")
    if hook is None or not hook.__file__ or os.path.realpath(hook.__file__) != os.path.realpath(filename):
        return
    selected = select_checkout(arguments)
    automatic_paths = sys.path
    if not getattr(sys.flags, "safe_path", False):
        script = arguments[0] if arguments else ""
        automatic = os.getcwd() if script in {"", "-", "-c", "-m"} else os.path.dirname(os.path.abspath(script))
        if os.path.realpath(automatic) == selected:
            sys.path[:] = [entry for entry in sys.path if os.path.realpath(entry) != selected]
            automatic_paths = [automatic, *sys.path]
        elif (not os.path.isdir(os.path.join(automatic, "scripts"))
              and not automatic.rstrip(os.sep).endswith(os.sep + "lib/python_startup")):
            automatic_paths = [automatic, *sys.path]
    state = sys.modules["_devtools_checkout"]
    # Python adds its automatic path after this hook returns.
    state.__dict__["completed_selection"] = (selected, _selection_inputs(automatic_paths))
    attributes: _CheckoutStartupAttributes = state.__dict__
    if "ready" in attributes:
        attributes.pop("ready")()


def _retained_startup_hooks(attributes: _CheckoutStartupAttributes) -> list[ModuleType]:
    return attributes.setdefault("startup_hooks", [])


def next_sitecustomize(filename: str, search: list[str] | None = None) -> None:
    """Run the next hook after this hook's directory."""
    directory = os.path.realpath(os.path.dirname(filename))
    remaining: list[str] = []
    passed_own = False
    for entry in sys.path if search is None else search:
        if os.path.realpath(entry) == directory:
            passed_own = True
        elif passed_own and not entry.rstrip(os.sep).endswith(os.sep + "lib/python_startup"):
            # Continue past redundant copies of this startup helper.
            remaining.append(entry)
    spec = PathFinder.find_spec("sitecustomize", remaining)
    if spec is not None and spec.loader is not None:
        module = module_from_spec(spec)
        attributes = _checkout_attributes(sys.modules["_devtools_checkout"])
        # Keep hook contexts active for the process lifetime.
        hooks = _retained_startup_hooks(attributes)
        # Selection removed startup directories from sys.path, so a following startup hook continues from this search.
        attributes["startup_search"] = remaining
        try:
            spec.loader.exec_module(module)
        finally:
            _ = attributes.pop("startup_search", None)
        hooks.append(module)


def _checkout_attributes(state: ModuleType) -> _CheckoutStartupAttributes:
    # A declared return type keeps the typed view; an annotated local narrows back to dict.
    return state.__dict__


def _startup_search() -> list[str] | None:
    """Return the search that an earlier startup hook passes to this hook."""
    state = sys.modules.get("_devtools_checkout")
    return _checkout_attributes(state).get("startup_search") if state is not None else None


# Reuse this module when an entry loads package_root.py.
if __name__ in sys.modules:
    _ = sys.modules.setdefault("_devtools_python_startup", sys.modules[__name__])


if __name__ == "sitecustomize":
    # Continue the search of an earlier hook, or save the hook order before selection removes this startup directory.
    following = _startup_search()
    if following is None:
        following = sys.path[:]
    try:
        _ = start_process(sys.argv)
    except Exception as error:
        # Python normally prints the error and continues without the hook.
        if os.environ.get("DEVTOOLS_TEST_MESSAGE_GUARD"):
            raise SystemExit(f"Test startup failed: {error}") from error
        raise
    # Python diagnoses an ordinary secondary hook failure and continues.
    next_sitecustomize(__file__, following)
    finish_startup(__file__, sys.argv)


if __name__ == "__main__":
    if sys.argv[1] == "watchdog":
        _watch_direct_test(int(sys.argv[2]), sys.argv[3])
    else:
        _observe_direct_test(int(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]), sys.argv[4], sys.argv[5])
