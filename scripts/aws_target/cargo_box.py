"""Send a local Cargo tree to a CPU box and check its nextest result."""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from threading import Lock
import time
import tomllib
from typing import BinaryIO, cast

from scripts.aws_target import gate_box, gate_source, ledger
from scripts.aws_target.gpu_command_policy import nextest_name_filters
from scripts.aws_target.gpu_trial_records import string_list
from scripts.lib import build_folders, conf, process_supervisor
from scripts.production.gate import process_memory_mib


SENSITIVE_WORD = r'(?:SECRET|PASSWORD|TOKEN|CREDENTIALS|KEY)'
CREDENTIAL = re.compile(r'\b(?:\w*_)?' + SENSITIVE_WORD + r'(?:_\w*)?\b', re.I)
# Match the whole name once, even when no equals sign follows it.
ASSIGNMENT = re.compile('(?>' + CREDENTIAL.pattern + r')[ \t]*=', re.I)
VALUE = re.compile(r'[^\r\n]*')
SIGNED_LINK = re.compile(r'https?://[^\s?#]+\?[^\s#]+', re.IGNORECASE)
GUEST_REPO = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Passed:
    report: dict[str, object]


@dataclass(frozen=True)
class Failed:
    report: dict[str, object]


@dataclass(frozen=True)
class NotRun:
    reason: str


@dataclass(frozen=True)
class GuestError(NotRun):
    report: dict[str, object]


def version(output: str) -> str:
    match = re.search(r'^cargo-nextest (\d+\.\d+\.\d+)(?:\s|$)', output, re.MULTILINE)
    if not match:
        raise ValueError('Cannot read the cargo-nextest version')
    return match[1]


def test_environment(value: object) -> dict[str, str]:
    from scripts.aws_target.gpu_size_trial import read_test_environment
    values = read_test_environment(value)
    for name, entry in values.items():
        if (CREDENTIAL.fullmatch(name)
                or SIGNED_LINK.search(entry)):
            raise ValueError(f'Refused credentials or a signed link in {name}')
    return values


def request(repo: Path, commit: str, folder: Path, arguments: Sequence[str], environment: Mapping[str, str],
            *, guest: Path = GUEST_REPO) -> dict[str, object]:
    from scripts.production import gate

    _ = nextest_name_filters(arguments)
    tests = test_environment(dict(environment))
    release = version(subprocess.check_output(['cargo-nextest', 'nextest', '--version'], text=True))
    head = gate_source.git(guest, 'rev-parse', '--verify', 'HEAD^{commit}')
    tree = gate_source.git(guest, 'rev-parse', head + '^{tree}')
    candidate = gate_source.git(repo, 'rev-parse', '--verify', '--end-of-options', commit + '^{commit}')
    candidate_tree = gate_source.git(repo, 'rev-parse', candidate + '^{tree}')
    source = folder / 'cargo'
    source.mkdir()
    try:
        gate_source.archive(repo, source, (candidate,))
        gate_source.archive(guest, folder, (head,))
    except BaseException:
        for pack in (source, folder):
            (pack / gate_source.SOURCE_ARCHIVE).unlink(missing_ok=True)
        raise
    return {'task': 'cargo', 'unit': gate.aws_run_unit(repo), 'attempt': folder.name, 'commit': head, 'tree': tree, 'head': head,
            'origin_main': head, 'origin_main_tree': tree, 'origin': 'local', 'source_key': '',
            'source_form': gate_source.SOURCE_FORM, 'modules': [], 'mode': 'test-affected', 'split': True,
            'cargo_commit': candidate, 'cargo_tree': candidate_tree, 'nextest_version': release,
            'arguments': list(arguments), 'test_environment': tests}


def read_result(row: dict[str, object], task: dict[str, object]) -> Passed | Failed | NotRun:
    if row.get('verdict') == 'error':
        reason = ledger.text(row, 'error')
        return GuestError(reason, row) if 'gate_s' in row else NotRun(reason)
    gate_box.validate_cargo_result(row, task)
    return Passed(row) if row['verdict'] == 'pass' else Failed(row)


def outcome(folder: Path, task: dict[str, object], status: dict[str, object]) -> Passed | Failed | NotRun:
    from scripts.aws_target.cloud_gate_run import outcome_result
    if status.get('status') != 'complete':
        return NotRun(str(status.get('reason') or 'The box returned no Cargo result'))
    try:
        return read_result(outcome_result(folder, status), task)
    except (OSError, KeyError, TypeError, ValueError) as error:
        return NotRun(f'Cannot read the Cargo result. {error}')


def run_guest(root: Path, task: dict[str, object], links: Mapping[str, object],
              get: Callable[[str, Path], None]) -> dict[str, object]:
    settings = conf.read(root / 'repo/config/cloud_gate.conf')
    work = root / 'cargo'
    work.mkdir()
    commit, tree = ledger.text(task, 'cargo_commit'), ledger.text(task, 'cargo_tree')
    source = gate_box.restore_current_files(work, {'commit': commit, 'tree': tree,
        'source_sha256': str(links['cargo_sha256'])}, {'origin_main': commit, 'origin_main_tree': tree},
        lambda _, path: get('cargo_source', path), cargo_source=True)
    budget = float(str(links['expires'])) - time.time() - settings.number('result_margin_s')
    return run(source, task, root / 'gate.log', debug=settings.value('cargo_test.debug_info', conf.on_off),
               seconds=min(budget, float(str(links['module_time_limit_s']))),
               memory_mib=settings.number('gate_box_module_memory_gib') * 1024)


class LoggedError(ValueError):
    """The command already wrote this error to stderr."""


def compile_error(source: Path, diagnostics: list[dict[str, object]], stderr: str) -> bool:
    failed: set[str] = set()
    lines = iter(stderr.split('\n'))
    for line in lines:
        if line.lstrip().startswith(('LLVM ERROR:', 'rustc-LLVM ERROR:')):
            return False
        if re.match(r"\s*(?:signal: 9, SIGKILL|No space left on device|Input/output error|out of memory|"
                    + r"process didn't exit successfully)\b", line, re.I):
            return False
        if not line.startswith(('error:', 'Caused by:')):
            continue
        summary = re.fullmatch(r"error: could not compile `([^`]+)`(?: \([^)]+\))?(?: due to .*)?", line)
        if summary:
            failed.add(summary[1])
        elif not re.fullmatch(r'error: command .* exited with code 101', line):
            if line == 'Caused by:':
                line += ' ' + next(lines, '').strip()
            raise LoggedError(line)
    errors: set[str] = set()
    for event in diagnostics:
        if event.get('reason') != 'compiler-message':
            continue
        message = ledger.mapping(event['message'])
        level = message.get('level')
        if level in ('warning', 'note', 'help', 'failure-note'):
            continue
        header = ledger.text(message, 'message')
        code = message.get('code')
        if (level != 'error' or not code or ledger.mapping(code).get('code') not in ('E0308', 'E0425')
                or re.search(r'\(os error \d+\)', header)
                or re.match(r'(?:(?:proc(?:edural)?[- ]|derive |attribute )?macro(?: derive)?|build script) panicked\b', header, re.I)):
            raise ValueError(header)
        manifest = Path(ledger.text(event, 'manifest_path')).resolve()
        kinds = string_list(ledger.mapping(event['target'])['kind'])
        if not manifest.is_relative_to(source) or not kinds or {'custom-build', 'proc-macro'}.intersection(kinds):
            return False
        for span in ledger.rows(message, 'spans'):
            path = (source / ledger.text(span, 'file_name')).resolve()
            if (span.get('is_primary') is True and not span.get('expansion') and path.suffix == '.rs'
                    and path.is_relative_to(manifest.parent) and path.is_file()):
                break
        else:
            return False
        package = ledger.mapping(cast(object, tomllib.loads(manifest.read_text())['package']))
        errors.add(ledger.text(package, 'name'))
    return bool(failed) and failed == errors


LOG_BLOCK = 65536
MAX_LOG_RECORD = 1024 * 1024
# Consume unsigned links too. This avoids a new scan at each embedded URL.
LOG_LINK = re.compile(r'https?://[^\s?#]+(\?[^\s#]+)?', re.I)


def log_blocks(file: BinaryIO, start: int, end: int) -> Iterator[bytes]:
    """Read a fixed range without moving the child's write position."""
    while start < end:
        block = os.pread(file.fileno(), min(LOG_BLOCK, end - start), start)
        if not block:
            raise OSError('Incomplete Cargo output')
        yield block
        start += len(block)


def secret_suffix(text: bytearray, secret: bytes) -> int:
    """Find the longest secret prefix at the end of the record in linear time."""
    size = min(len(text), len(secret))
    if not size:
        return 0
    prefix = [0] * size
    matched = 0
    for index in range(1, size):
        while matched and secret[index] != secret[matched]:
            matched = prefix[matched - 1]
        if secret[index] == secret[matched]:
            matched += 1
        prefix[index] = matched
    matched = 0
    for char in text[-size:]:
        while matched and char != secret[matched]:
            matched = prefix[matched - 1]
        if char == secret[matched]:
            matched += 1
    return matched


@dataclass
class CargoMemory:
    root: Path
    limit: int
    initial: os.statvfs_result
    peak: int = 0
    program_peak: int = 0
    temporary_peak: int = 0
    error: str = ''

    def check_capacity(self) -> None:
        free = self.initial.f_bavail * self.initial.f_frsize
        if free < self.limit:
            raise RuntimeError(f'The temporary memory folder {self.root} has {free / 2**30:.6g} GiB free. '
                               + f'The Cargo box limit is {self.limit / 2**30:.6g} GiB.')

    def sample(self, programs: int) -> None:
        if self.error:
            raise RuntimeError(self.error)
        space = os.statvfs(self.root)
        # Each box runs one job. This includes open files that the job already unlinked.
        files = max(0, self.initial.f_bavail - space.f_bavail) * space.f_frsize
        self.program_peak = max(self.program_peak, programs)
        self.temporary_peak = max(self.temporary_peak, files)
        self.peak = max(self.peak, programs + files)
        if self.peak > self.limit:
            self.error = (f'The Cargo box reached its memory limit. Programs {programs / 2**30:.4g} GiB, '
                          f'temporary files {files / 2**30:.4g} GiB, limit {self.limit / 2**30:.4g} GiB')
        if self.error:
            raise RuntimeError(self.error)

    def summary(self) -> str:
        capacity = self.initial.f_blocks * self.initial.f_frsize
        return (f'Cargo memory bytes tmp_peak={self.temporary_peak} '
                f'root_size={capacity} program_peak={self.program_peak}')


def run(source: Path, task: dict[str, object], log: Path, *, debug: bool, seconds: float,
        memory_mib: float) -> dict[str, object]:
    from scripts.aws_target.gpu_size_trial import check_nextest_pass, nextest_options
    root = source.parent
    started = time.monotonic()
    deadline = started + seconds
    prepared: float | None = None
    report = {key: task[key] for key in ('cargo_commit', 'cargo_tree', 'arguments', 'nextest_version')}
    report.update(gate_started_at=time.time(), verdict='error', memory_peak_bytes=0, exit_code=-1, passed=0, failed=0, skipped=0,
                  crates={}, preparation_s=0., build_s=0., test_s=0.)
    sessions: set[int] = set()
    sampling = Lock()
    limit = int(memory_mib * 1024**2)
    next_sample = 0.
    private = {name: str(root / name) for name in ('HOME', 'RUSTUP_HOME', 'CARGO_HOME', 'CARGO_TARGET_DIR')}
    env = {name: os.environ[name] for name in ('PATH', 'LANG', 'LC_ALL', 'LOCALE_ARCHIVE', 'USER', 'LOGNAME',
           'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS', 'NIX_PATH', 'NIX_REMOTE', 'NIX_SSL_CERT_FILE',
           'SSL_CERT_FILE', 'TZDIR') if name in os.environ}
    env.update(private)
    env['PATH'] = os.pathsep.join(path for path in env['PATH'].split(os.pathsep)
                                  if path and Path(path).name != 'build-tool-tripwires')

    writing = Lock()
    secret_bytes: list[bytes] = []
    known: re.Pattern[str] | None = None

    def redact(text: str, cut: int | None = None) -> str:
        # Keep the furthest end at each start. The final scan joins adjacent ranges too.
        ends: list[int] = []

        def mark(start: int, end: int) -> None:
            if not ends:
                ends.extend([0] * (len(text) + 1))
            ends[start] = max(ends[start], end)

        if known:
            for match in known.finditer(text):
                mark(*match.span(1))
        if cut is not None:
            mark(cut, len(text))

        # A query parameter inside a signed link is not a separate assignment.
        links = [link.span() for link in LOG_LINK.finditer(text) if link[1]]
        for start, end in links:
            mark(start, end)
        index = value_end = 0
        for label in ASSIGNMENT.finditer(text):
            if label.start() < value_end:
                continue
            while index < len(links) and links[index][1] <= label.start():
                index += 1
            if index < len(links) and links[index][0] <= label.start():
                continue
            if value := VALUE.match(text, label.end()):
                value_end = value.end()
                mark(*value.span())

        if not ends:
            return text
        parts: list[str] = []
        cursor = 0
        for start, end in enumerate(ends):
            if end:
                if start > cursor or not parts:
                    parts.extend((text[cursor:start], '[redacted]'))
                cursor = max(cursor, end)
        return ''.join(parts) + text[cursor:]

    def write_log(text: str) -> None:
        with writing, log.open('a', encoding='utf-8') as stream:
            print(redact(text).removesuffix('\n'), file=stream)

    def log_records(file: BinaryIO, start: int, end: int) -> None:
        if start == end:
            return
        record = bytearray()
        omitted = False
        with writing, log.open('a', encoding='utf-8') as stream:
            for block in log_blocks(file, start, end):
                start += len(block)
                parts = block.split(b'\n')
                for index, part in enumerate(parts):
                    omitted = omitted or len(record) + len(part) > MAX_LOG_RECORD
                    if not omitted:
                        record.extend(part)
                    final = index == len(parts) - 1
                    if final and (start < end or not (record or omitted)):
                        break
                    if omitted:
                        print('[record over 1 MiB omitted]', file=stream)
                    else:
                        cut = None
                        if final:
                            tail = max((secret_suffix(record, secret) for secret in secret_bytes), default=0)
                            if tail:
                                cut = len(record[:-tail].decode(errors='replace'))
                        print(redact(record.decode(errors='replace'), cut), file=stream)
                    record.clear()
                    omitted = False

    def raw(file: BinaryIO) -> str:
        _ = file.seek(0)
        return b''.join(iter(lambda: file.read(65536), b'')).decode(errors='replace')

    def sample() -> None:
        memory.sample(int(sum(process_memory_mib(sessions).values()) * 1024**2))

    def command(words: list[str], *, test: bool = False) -> tuple[str, str]:
        nonlocal next_sample
        if time.monotonic() >= deadline:
            raise TimeoutError('The Cargo box reached its time limit')
        with tempfile.TemporaryFile(dir=root) as output, tempfile.TemporaryFile(dir=root) as errors:
            logged = scanned = 0
            try:
                with process_supervisor.launch(words, cwd=source, env=env, stdout=output, stderr=errors) as child:
                    with sampling:
                        sessions.add(child.session_id)
                        next_sample = 0.
                    try:
                        while True:
                            with sampling:
                                if time.monotonic() >= next_sample:
                                    sample()
                                    next_sample = time.monotonic() + .1
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise TimeoutError('The Cargo box reached its time limit')
                            try:
                                code = child.wait(timeout=min(remaining, .1))
                                with sampling:
                                    sample()
                                break
                            except subprocess.TimeoutExpired:
                                if test:
                                    end = os.fstat(errors.fileno()).st_size
                                    complete = logged
                                    for block in log_blocks(errors, scanned, end):
                                        if (newline := block.rfind(b'\n')) >= 0:
                                            complete = scanned + newline + 1
                                        scanned += len(block)
                                    if complete > logged:
                                        log_records(errors, logged, complete)
                                        logged = complete
                    finally:
                        with sampling:
                            sessions.remove(child.session_id)
            finally:
                original = sys.exception()
                try:
                    if not test:
                        log_records(output, 0, os.fstat(output.fileno()).st_size)
                    log_records(errors, logged, os.fstat(errors.fileno()).st_size)
                except OSError:
                    if original is None:
                        raise
            if test or code:
                report['exit_code'] = code
            if code and not test:
                raise RuntimeError(f'{Path(words[0]).name} failed during Cargo preparation (exit {code})')
            if test:
                return raw(output), raw(errors)
            return raw(output) if '--version' in words else '', ''

    def execute(tmp: str) -> None:
        nonlocal secret_bytes, known, prepared
        entries = ledger.mapping(task['test_environment'])
        secrets = sorted({part for k, v in entries.items() if CREDENTIAL.fullmatch(k) and isinstance(v, str)
                          for part in v.splitlines() if part},
                         key=len, reverse=True)
        if secrets:
            secret_bytes = [value.encode() for value in secrets]
            known = re.compile('(?=(' + '|'.join(map(re.escape, secrets)) + '))')
        args = string_list(task['arguments'])
        _ = nextest_name_filters(args)
        release = ledger.text(task, 'nextest_version')
        if not re.fullmatch(r'\d+\.\d+\.\d+', release):
            raise ValueError('Invalid cargo-nextest version')
        for folder in private.values():
            Path(folder).mkdir(mode=0o700)
        private['TMPDIR'] = tmp
        env['TMPDIR'] = tmp
        toolchain = ledger.mapping(cast(object, tomllib.loads((source / 'rust-toolchain.toml').read_text())['toolchain']))
        install = ['rustup', 'toolchain', 'install', ledger.text(toolchain, 'channel'), '--profile', 'minimal', '--no-self-update']
        for component in string_list(toolchain.get('components', [])):
            install.extend(['--component', component])
        tools = root / 'nextest'
        tools.mkdir()
        archive = str(root / 'nextest.tar.gz')

        def download() -> None:
            _ = command(['curl', '--fail', '--silent', '--show-error', '--location', '--output', archive,
                         f'https://get.nexte.st/{release}/linux-musl'])
            _ = command(['tar', '-xzf', archive, '-C', str(tools)])
            if version(command([str(tools / 'cargo-nextest'), 'nextest', '--version'])[0]) != release:
                raise ValueError('The cargo-nextest version differs from the request')

        with ThreadPoolExecutor(max_workers=3) as pool:
            rust = pool.submit(command, install)
            binary = pool.submit(download)
            shell_file = root / 'shell.env'
            _ = command(['nix', '--extra-experimental-features', 'nix-command flakes', 'develop', str(source),
                '--command', 'bash', '-c', 'env -0 > "$1"', 'bash', str(shell_file)])
            _ = rust.result()
            binary.result()
        shell = shell_file.read_text()
        env.update(dict(item.split('=', 1) for item in shell.split('\0') if '=' in item))
        for name in ('TMP', 'TEMP', 'TEMPDIR', 'NIX_BUILD_TOP'):
            _ = env.pop(name, None)
        env.update(test_environment(task['test_environment']))
        _ = env.pop('CARGO_PROFILE_DEV_DEBUG', None)
        env.update(private)
        compiler = next((root / 'RUSTUP_HOME/toolchains').iterdir()) / 'bin'
        cargo = str(compiler / 'cargo')
        env.update(CARGO=cargo, RUSTC=str(compiler / 'rustc'), RUSTDOC=str(compiler / 'rustdoc'),
                   CARGO_TERM_COLOR='never', NEXTEST_EXPERIMENTAL_LIBTEST_JSON='1')
        env['PATH'] = os.pathsep.join([str(tools), str(compiler), *(path for path in env['PATH'].split(os.pathsep)
                                      if path and Path(path).name != 'build-tool-tripwires')])
        _ = command([cargo, 'fetch', '--locked'])
        if not debug:
            env['CARGO_PROFILE_DEV_DEBUG'] = '0'
        prepared = time.monotonic()
        report['preparation_s'] = prepared - started
        locked, _, empty_policy = nextest_options(args)
        stdout, stderr = command([cargo, 'nextest', 'run', *locked, *empty_policy, '--cargo-message-format', 'json',
                          '--color', 'never', '--message-format', 'libtest-json',
                          '--message-format-version', '0.1', *args], test=True)
        elapsed = time.monotonic() - prepared
        summary = re.search(r'Summary\s+\[\s*([\d.]+)s\]', stderr)
        tests = min(elapsed, float(summary[1])) if summary else 0.
        report.update(test_s=tests, build_s=elapsed - tests)
        diagnostics: list[dict[str, object]] = []
        crates: dict[str, dict[str, int]] = {}
        for line in stdout.removesuffix('\n').split('\n') if stdout else ():
            event = ledger.mapping(cast(object, json.loads(line)))
            if event.get('reason') == 'compiler-message':
                diagnostics.append(event)
                rendered = ledger.mapping(event['message']).get('rendered')
                if isinstance(rendered, str):
                    write_log(rendered)
            if event.get('type') != 'test':
                continue
            status = {'ok': 'passed', 'failed': 'failed', 'ignored': 'skipped'}.get(str(event.get('event')))
            if status:
                name = ledger.text(event, 'name')
                crate = name.partition('$')[0].partition('::')[0]
                counts = crates.setdefault(crate, dict(passed=0, failed=0, skipped=0))
                counts[status] += 1
                if status == 'failed':
                    write_log(f"{name} {event.get('stdout', '')}")
        report.update(crates=crates)
        for key in ('passed', 'failed', 'skipped'):
            report[key] = sum(counts[key] for counts in crates.values())
        code = report['exit_code']
        if code == 0:
            check_nextest_pass(stdout, stderr, args)
            report['verdict'] = 'pass'
        elif (code == 100 and report['failed']) or (code == 101 and compile_error(source, diagnostics, stderr)):
            report['verdict'] = 'fail'
        else:
            raise RuntimeError(f'Cargo nextest stopped without a test verdict (exit {code})')

    def record_error(error: Exception) -> None:
        report['verdict'] = 'error'
        if prepared is None:
            report['preparation_s'] = time.monotonic() - started
        elif not report['build_s'] and not report['test_s']:
            report['build_s'] = time.monotonic() - prepared
        reason = str(error) or 'The Rust toolchain is missing'
        report['error'] = redact(reason)
        try:
            if not isinstance(error, LoggedError):
                write_log(reason)
        except OSError as log_error:
            error.add_note(f'Cannot write the Cargo log. {log_error}')

    try:
        memory_root = build_folders.configured_gate_root()
        memory = CargoMemory(memory_root, limit, os.statvfs(memory_root))
        try:
            memory.check_capacity()
            with tempfile.TemporaryDirectory(dir=memory_root) as tmp:
                execute(tmp)
        finally:
            report['memory_peak_bytes'] = memory.peak
            original = sys.exception()
            try:
                write_log(memory.summary())
            except OSError as log_error:
                if original is None:
                    raise
                original.add_note(f'Cannot write the Cargo memory log. {log_error}')
    except (OSError, ValueError, RuntimeError, KeyError, StopIteration, TypeError) as error:
        record_error(error)
    report.update(gate_finished_at=time.time(), gate_s=time.monotonic() - started)
    return report
