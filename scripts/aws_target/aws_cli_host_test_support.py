"""Run AWS CLI commands from a preloaded host in the interpreter of the installed CLI.

The real CLI test runs about 557 commands. A new CLI process costs about 0.7 CPU s,
and most of that cost is the import of the CLI's libraries.

The host runs the start of the wrapped CLI program up to its import of awscli. Then it imports
awscli.clidriver, the module that the program imports. Three import effects depend on one command,
so each child makes them again with the environment of its command:
1. awscli reads AWS_DATA_PATH at import, so the child imports awscli again.
2. awscli.logger starts the native CRT logger thread. A fork keeps no thread, so the host defers
   that one call and each child makes it.
3. Some modules keep paths made from HOME, such as the SSO token cache folder. The host has an
   empty HOME of its own and finds each such value; the child puts its own HOME in its place.
The host refuses to start when a thread runs or when a value made from HOME is in a place that it
cannot change. The child then runs the wrapped program as __main__.
Each command still runs the real CLI code from a clean fork; nothing carries from one command to the next.

The host runs only on Linux, because macOS can crash in a fork. Elsewhere, and for a CLI that is not
a Python program behind a bash or Python start, commands use a new process.
This file imports nothing from the repository, because the host runs outside its interpreter.
"""
from __future__ import annotations

import base64
from collections.abc import Callable, Generator, Sequence
import contextlib
import importlib
from importlib.abc import MetaPathFinder
from importlib.machinery import ModuleSpec
import io
import json
import os
from pathlib import Path
import runpy
import select
import shutil
import site
import signal
import subprocess
import sys
import tempfile
import threading
from types import FunctionType, ModuleType, TracebackType
from typing import TypedDict, cast, override

# The module that the wrapped program imports, and the plugin module that each command loads.
PRELOAD = ('awscli.clidriver', 'awscli.handlers')
# The host never runs more than this many children at the same time.
HOST_LIMIT = 8
# Bash runs the wrapper with exec replaced. A bare Python then prints the program and the environment
# that exec would give it.
_PROBE = ('exec() { if [ "$1" = -a ]; then shift 2; fi; "$PROBE_PYTHON" -I -S -c "$PROBE_PRINT" "$1"; builtin exit; }; '
          'PROBE_PYTHON=$1 PROBE_PRINT=$2; set --; . "$0"')
_PRINT = ('import os, sys; sys.stdout.buffer.write(b"\\0".join([os.fsencode(sys.argv[1])] + '
          '[name + b"=" + value for name, value in os.environb.items()]))')


class Request(TypedDict):
    arguments: list[str]
    environment: dict[str, str]
    timeout: float


class Reply(TypedDict):
    timeout: bool
    code: int
    stdout: str
    stderr: str


class _CliImport(Exception):
    pass


class _StopAtCli(MetaPathFinder):
    @override
    def find_spec(self, fullname: str, path: Sequence[str] | None, target: ModuleType | None = None,
                  /) -> ModuleSpec | None:
        if fullname == 'awscli':
            raise _CliImport
        return None


class _HomeValue:
    """One value made from the HOME of the host, and the place that keeps it."""

    def __init__(self, holder: object, key: str | int, value: str) -> None:
        self.holder: object = holder
        self.key: str | int = key
        self.value: str = value

    def put(self, home: str, new_home: str) -> None:
        value = self.value.replace(home, new_home)
        key = self.key
        if isinstance(key, int):
            function = cast(FunctionType, self.holder)
            defaults = list(cast(tuple[object, ...], function.__defaults__ or ()))
            defaults[key] = value
            function.__defaults__ = tuple(defaults)
        elif isinstance(self.holder, dict):
            holder = cast(dict[str, object], self.holder)
            holder[key] = value
        else:
            setattr(self.holder, key, value)


def _function(value: object) -> FunctionType | None:
    # Read no attribute of other objects: a lazy module object imports when it is read.
    if isinstance(value, (staticmethod, classmethod)):
        inner = cast(object, value.__func__)
        return inner if isinstance(inner, FunctionType) else None
    return value if isinstance(value, FunctionType) else None


def _contains(value: object, home: str) -> bool:
    if isinstance(value, str):
        return home in value
    if isinstance(value, dict):
        items = cast(dict[object, object], value)
        return any(_contains(key, home) or _contains(item, home) for key, item in items.items())
    if isinstance(value, (tuple, list, set, frozenset)):
        items = cast(tuple[object, ...] | list[object] | set[object] | frozenset[object], value)
        return any(_contains(item, home) for item in items)
    return False


def _home_values(names: set[str], home: str) -> list[_HomeValue]:
    """Find each value made from HOME in the modules, classes and function defaults that the preload made."""
    found: list[_HomeValue] = []

    def defaults(function: FunctionType) -> None:
        for index, value in enumerate(cast(tuple[object, ...], function.__defaults__ or ())):
            if isinstance(value, str) and home in value:
                found.append(_HomeValue(function, index, value))
            elif _contains(value, home):
                raise SystemExit(f'{function.__qualname__} keeps a default made from HOME in a container')
        if _contains(function.__kwdefaults__ or {}, home):
            raise SystemExit(f'{function.__qualname__} keeps a keyword default made from HOME')

    def scan(holder: object, values: dict[str, object], owner: str, place: str) -> None:
        for key, value in values.items():
            function = _function(value)
            if isinstance(value, str) and home in value:
                found.append(_HomeValue(holder, key, value))
            elif function is not None and function.__module__ == owner:
                defaults(function)
            elif isinstance(value, type) and value.__module__ == owner and place == 'module':
                scan(value, cast(dict[str, object], dict(vars(value))), owner, 'class')
            elif _contains(value, home):
                raise SystemExit(f'{owner} keeps {key}, a container with a value made from HOME')

    for name in sorted(names):
        module = sys.modules[name]
        scan(vars(module), cast(dict[str, object], vars(module)), name, 'module')
    return found


def _load(wrapped: str) -> tuple[str, list[_HomeValue]]:
    sys.path[0] = os.path.dirname(wrapped)
    finder = _StopAtCli()
    sys.meta_path.insert(0, finder)
    try:
        _ = runpy.run_path(wrapped, run_name='aws_cli_host')
    except _CliImport:
        pass
    else:
        raise SystemExit(f'{wrapped} did not import awscli')
    finally:
        sys.meta_path.remove(finder)
    before = set(sys.modules)
    crt = importlib.import_module('awscrt.io')
    start_logging = cast(object, getattr(crt, 'init_logging'))
    setattr(crt, 'init_logging', _defer_logging)
    try:
        for name in PRELOAD:
            _ = importlib.import_module(name)
    finally:
        setattr(crt, 'init_logging', start_logging)
    if _deferred != [_LOGGING_CALL]:
        raise SystemExit(f'awscli.logger did not make its one known CRT logging call: {_deferred}')
    if len(os.listdir('/proc/self/task')) != 1:
        raise SystemExit('the preloaded modules started a thread, so a fork is not safe')
    home = os.path.expanduser('~')
    return home, _home_values(set(sys.modules) - before, home)


# awscli.logger makes this call at import: init_logging(LogLevel.NoLogs, 'stderr').
_LOGGING_CALL = ('NoLogs', 'stderr')
_deferred: list[tuple[str, str]] = []


def _defer_logging(level: object, target: str) -> None:
    _deferred.append((str(getattr(level, 'name', level)), target))


def _start_logging() -> None:
    crt = importlib.import_module('awscrt.io')
    levels = cast(object, getattr(crt, 'LogLevel'))
    level = cast(object, getattr(levels, _LOGGING_CALL[0]))
    start = cast(Callable[[object, str], None], getattr(crt, 'init_logging'))
    start(level, _LOGGING_CALL[1])


def _child(wrapped: str, request: Request, home: tuple[str, list[_HomeValue]], output: int, error: int,
           encoding: str, errors: str) -> None:
    empty = os.open(os.devnull, os.O_RDONLY)
    _ = os.dup2(empty, 0)
    _ = os.dup2(output, 1)
    _ = os.dup2(error, 2)
    os.environ.clear()
    os.environ.update(request['environment'])
    tempfile.tempdir = None
    sys.stdin = io.TextIOWrapper(io.FileIO(0, 'r', closefd=False), encoding=encoding, errors=errors)
    sys.stdout = io.TextIOWrapper(io.FileIO(1, 'w', closefd=False), encoding=encoding, errors=errors)
    sys.stderr = io.TextIOWrapper(io.FileIO(2, 'w', closefd=False), encoding=encoding, errors='backslashreplace',
                                  line_buffering=True)
    sys.argv = [wrapped, *request['arguments'][1:]]
    site.USER_BASE = None
    site.USER_SITE = None
    _ = site.getusersitepackages()
    host_home, values = home
    new_home = os.path.expanduser('~')
    for value in values:
        value.put(host_home, new_home)
    _start_logging()
    _ = importlib.reload(sys.modules['awscli'])
    # The interpreter ends this child like the real program: an exit code, or a traceback and exit 1.
    _ = runpy.run_path(wrapped, run_name='__main__')
    raise SystemExit(0)


def _wait(pid: int, timeout: float) -> int | None:
    descriptor = os.pidfd_open(pid)
    try:
        ready, _, _ = select.select([descriptor], [], [], timeout)
    finally:
        os.close(descriptor)
    if not ready:
        os.kill(pid, signal.SIGKILL)
        _ = os.waitpid(pid, 0)
        return None
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])


def _read(file: io.BufferedRandom) -> str:
    _ = file.seek(0)
    return base64.b64encode(file.read()).decode()


def main() -> None:
    wrapped = sys.argv[1]
    requests = os.fdopen(os.dup(0), 'r', encoding='utf-8')
    replies = os.fdopen(os.dup(1), 'w', encoding='utf-8')
    encoding, errors = sys.stdout.encoding, sys.stdout.errors or 'strict'
    home = _load(wrapped)
    output, error = tempfile.TemporaryFile(), tempfile.TemporaryFile()
    _ = replies.write('ready\n')
    replies.flush()
    for line in requests:
        request = cast(Request, json.loads(line))
        for file in (output, error):
            _ = file.seek(0)
            _ = file.truncate()
        pid = os.fork()
        if pid == 0:
            requests.close()
            replies.close()
            _child(wrapped, request, home, output.fileno(), error.fileno(), encoding, errors)
        code = _wait(pid, request['timeout'])
        reply: Reply = {'timeout': code is None, 'code': code or 0, 'stdout': _read(output), 'stderr': _read(error)}
        _ = replies.write(json.dumps(reply) + '\n')
        replies.flush()


class _Start(TypedDict):
    interpreter: list[str]
    wrapped: str
    environment: dict[str, str]


def _shebang(path: str) -> list[str]:
    with open(path, 'rb') as source:
        first = source.readline(4096)
    if not first.startswith(b'#!'):
        return []
    return os.fsdecode(first[2:]).split()


def _start(program: str, environment: dict[str, str]) -> _Start | None:
    """Find the interpreter, the wrapped program and the environment of one real start."""
    interpreter = _shebang(program)
    if interpreter and Path(interpreter[0]).name.startswith('python'):
        return {'interpreter': interpreter, 'wrapped': program, 'environment': environment}
    if not interpreter or Path(interpreter[0]).name != 'bash':
        return None
    probe = subprocess.run([*interpreter, '-c', _PROBE, program, sys.executable, _PRINT], env=environment,
                           capture_output=True, timeout=15, check=False)
    words = os.fsdecode(probe.stdout).split('\0')
    if probe.returncode != 0 or len(words) < 2 or not os.path.isfile(words[0]):
        return None
    wrapped = _shebang(words[0])
    if not wrapped or not Path(wrapped[0]).name.startswith('python'):
        return None
    started = dict(word.split('=', 1) for word in words[1:] if '=' in word)
    return {'interpreter': wrapped, 'wrapped': words[0], 'environment': started}


def _text(data: str) -> str:
    # The same decode as subprocess.run with text=True.
    return io.TextIOWrapper(io.BytesIO(base64.b64decode(data))).read()


class _Host:
    def __init__(self, start: _Start, home: Path) -> None:
        self.process: subprocess.Popen[str] = subprocess.Popen(
            [*start['interpreter'], __file__, start['wrapped']], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            env={**start['environment'], 'HOME': str(home)}, text=True, encoding='utf-8')
        stdout = self.process.stdout
        assert stdout is not None
        self.replies: io.TextIOWrapper = cast(io.TextIOWrapper, stdout)
        if self.replies.readline() != 'ready\n':
            raise RuntimeError(f'the AWS CLI host did not start: exit {self.process.wait()}')

    def run(self, arguments: list[str], environment: dict[str, str], timeout: float) -> Reply:
        stdin = self.process.stdin
        assert stdin is not None
        request: Request = {'arguments': arguments, 'environment': environment, 'timeout': timeout}
        _ = stdin.write(json.dumps(request) + '\n')
        stdin.flush()
        line = self.replies.readline()
        if not line:
            raise RuntimeError(f'the AWS CLI host stopped: exit {self.process.wait()}')
        return cast(Reply, json.loads(line))

    def close(self) -> None:
        stdin = self.process.stdin
        if stdin is not None:
            stdin.close()
        _ = self.process.wait()


class AwsCliHosts:
    """Give each AWS CLI command a fork of a preloaded host, or a new process where a host cannot run."""

    def __init__(self, home: Path) -> None:
        self.home: Path = home
        self.lock: threading.Condition = threading.Condition()
        self.idle: dict[tuple[str, ...], list[_Host]] = {}
        self.hosts: list[_Host] = []

    def __enter__(self) -> AwsCliHosts:
        return self

    def __exit__(self, kind: type[BaseException] | None, value: BaseException | None,
                 traceback: TracebackType | None) -> None:
        for host in self.hosts:
            host.close()

    def run(self, arguments: list[str], environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
        """Run one command like subprocess.run with capture_output, text and a timeout of 15 s."""
        program = shutil.which(arguments[0], path=environment.get('PATH'))
        start = _start(program, environment) if sys.platform == 'linux' and program else None
        if program is None or start is None:
            return subprocess.run(arguments, capture_output=True, text=True, env=environment, timeout=15, check=False)
        startup = tuple(f'{name}={value}' for name, value in sorted(start['environment'].items())
                        if name.startswith('PYTHON'))
        key = (*start['interpreter'], start['wrapped'], *startup)
        with self.borrowed(key, start) as host:
            reply = host.run([program, *arguments[1:]], start['environment'], 15)
        if reply['timeout']:
            raise subprocess.TimeoutExpired(arguments, 15)
        return subprocess.CompletedProcess(arguments, reply['code'], _text(reply['stdout']), _text(reply['stderr']))

    @contextlib.contextmanager
    def borrowed(self, key: tuple[str, ...], start: _Start) -> Generator[_Host]:
        with self.lock:
            while not self.idle.get(key) and len(self.hosts) >= HOST_LIMIT:
                _ = self.lock.wait()
            host = self.idle[key].pop() if self.idle.get(key) else None
            if host is None:
                self.home.mkdir(parents=True, exist_ok=True)
                host = _Host(start, self.home)
                self.hosts.append(host)
        try:
            yield host
        finally:
            with self.lock:
                self.idle.setdefault(key, []).append(host)
                self.lock.notify()


if __name__ == '__main__':
    main()
