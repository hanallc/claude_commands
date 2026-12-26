"""Exercise the Cargo box with local Git trees and fake build tools."""
from __future__ import annotations

from contextlib import nullcontext
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import cast
import unittest
from unittest import mock

from scripts.aws_target import cargo_box, gate_box, gate_source, ledger
from scripts.lib.conf_reads import CONF_READ_LOG, CONF_SHIFT_READ_LOG

MEMORY_ROOT = '/dev/shm'

TOOL = r'''
import os, sys
tool = os.path.basename(sys.argv[0])
args = sys.argv[1:]
case = os.path.basename(os.path.dirname(os.getcwd()))
if case == 'memory' and tool in ('rustup', 'nix'):
    import signal
    signal.pause()
if tool == 'rustup':
    assert args == ['toolchain','install','1.90.0','--profile','minimal','--no-self-update','--component','rustfmt']
    folder = os.path.join(os.environ['RUSTUP_HOME'], 'toolchains/test/bin')
    os.makedirs(folder)
    os.symlink(os.path.realpath(__file__), os.path.join(folder, 'cargo'))
elif tool == 'nix':
    assert 'develop' in args
    if case in ('prepare-memory-output', 'prepare-timeout-output'):
        import signal, subprocess
        from pathlib import Path
        child = subprocess.Popen([sys.executable,'-c','import signal; signal.pause()'], start_new_session=True)
        Path('child').write_text(str(child.pid))
        print('Nix stopped during setup', flush=True)
        print('Nix detail https://example.invalid/?signature=private', file=sys.stderr, flush=True)
        if case == 'prepare-timeout-output':
            print('first-priv', end='', flush=True)
        Path('printed').touch()
        signal.pause()
    if case == 'cut-overlap':
        os.write(1, b'private-X\xc3')
        sys.exit(1)
    if case in ('label-overlap', 'link-overlap', 'value-overlap'):
        print({'label-overlap': 'TEST_API_KEY=fixture',
               'link-overlap': 'https://example.invalid/?signature=private after',
               'value-overlap': 'left-middle-right'}[case])
        sys.exit(1)
    if case == 'cut-utf8':
        os.write(1, 'private-é'.encode()[:-1])
        sys.exit(1)
    if case == 'embedded-assignment':
        print('first-private TOKEN=second-private')
        sys.exit(1)
    if case == 'repeated':
        print('e')
        sys.exit(1)
    if case == 'multiline':
        print('TEST_API_KEY = "synthetic-nix";')
        print('first-private\nsecond-private')
        print('d'*65531 + ' first-private\nsecond-private end')
        print('f'*131072 + ' https://example.invalid/?X-Amz-Security-Token=private trailing detail')
        print('https://example.invalid/' + 'q'*131072 + '?signature=hidden after')
        sys.exit(1)
    if case == 'long':
        print('a'*65530 + ' TEST_API_KEY = "synthetic-nix";')
        print('b'*65530 + ' https://example.invalid/?signature=private end')
        print('x'*65530 + ' TOKEN_β=hidden')
        print('https://'*2048 + ' plain')
        print('KEY_'*262144)
        print('z'*1048576)
        print('omit-me' + 'w'*1048570)
        os.write(2, b'k'*65535 + b'\xff\xff\n')
    if case == 'hook-secret':
        print('Shell failure TEST_API_KEY=synthetic-example')
        print('Value from request: synthetic-received', file=sys.stderr)
        sys.exit(1)
    if case in ('hook', 'prepare'):
        print('Shell detail https://example.invalid/?signature=private')
        print('Shell warning https://example.invalid/?signature=private', file=sys.stderr)
    if case == 'prepare':
        print('Missing system library')
        sys.exit(1)
    print('Shell startup')
    if case == 'long':
        print('c'*65536, end='')
    assert args[-4:-1] == ['-c', 'env -0 > "$1"', 'bash']
    with open(args[-1], 'w') as shell:
        shell.write('LIBRARY_PATH=fixture\0PATH=build-tool-tripwires:' + os.environ['PATH'] + '\0')
elif tool == 'curl':
    assert args[-1] == 'https://get.nexte.st/0.9.143/linux-musl'
    open(args[args.index('--output')+1], 'a').close()
elif tool == 'tar':
    assert os.path.isfile(args[1])
    os.symlink(os.path.realpath(__file__), os.path.join(args[-1], 'cargo-nextest'))
elif tool == 'cargo' and args[0] == 'nextest':
    os.execvp('cargo-nextest', ['cargo-nextest', *args])
elif tool == 'cargo-nextest' and args == ['nextest', '--version']:
    print('cargo-nextest', '0.9.136' if case == 'version' else '0.9.143')
elif args == ['fetch', '--locked']:
    if case == 'fetch':
        print('Fetch failed https://example.invalid/?signature=private', file=sys.stderr)
        sys.exit(1)
    open('fetched', 'a').close()
else:
    import json
    assert tool == 'cargo-nextest'
    if case in ('locked','frozen'):
        assert os.path.exists('fetched') and args[:2] == ['nextest','run']
    else:
        assert os.path.exists('fetched') and args[:3] == ['nextest','run','--locked']
    with open('arguments', 'w') as output:
        json.dump(args, output)
    if case in ('empty', 'allowed'):
        print('Starting 0 tests across 0 binaries', file=sys.stderr)
        sys.exit(0)
    if case == 'exact':
        assert args[-4:] == ['--workspace','--','--exact','check']
    else:
        assert args[-1] == '--workspace'
    tmp = os.environ['TMPDIR']
    assert os.stat(tmp).st_mode & 0o777 == 0o700
    with open('environment', 'w') as output:
        json.dump(dict(os.environ), output)
    if case in ('timeout', 'orphan'):
        import subprocess
        from pathlib import Path
        child = subprocess.Popen([sys.executable,'-c','import signal; signal.pause()'], start_new_session=True)
        Path('child').write_text(str(child.pid))
        if case == 'timeout':
            child.wait()
    if case == 'final-record':
        print('Final detail https://example.invalid/?signature=private', file=sys.stderr, end='')
        sys.exit(101)
    if case == 'nextest-stderr-link':
        print('Test warning https://example.invalid/?signature=private', file=sys.stderr)
    if case == 'live':
        import select
        from pathlib import Path
        print('Live detail https://example.invalid/?signature=private', file=sys.stderr, flush=True)
        select.select([], [], [], 1)
        assert 'Live detail [redacted]' in Path('../gate.log').read_text()
    if case == 'compile-progress':
        print('   Compiling proc-macro2 v1.0.106', file=sys.stderr)
    faults = {'llvm':'LLVM ERROR: IO failure', 'rustc-llvm':'rustc-LLVM ERROR: IO failure on output stream: No space left on device',
              'bare-killed':'signal: 9, SIGKILL', 'bare-disk':'No space left on device',
              'bare-io':'Input/output error', 'bare-oom':'out of memory',
              'bare-process':"  process didn't exit successfully: rustc (signal: 9, SIGKILL)"}
    if case in faults:
        print(faults[case], file=sys.stderr)
    if case in faults or case in ('compile-and-ice', 'unsupported', 'compile-progress', 'identifier-killed', 'panic', 'rustc', 'compile', 'killed', 'disk', 'unknown', 'io', 'oom', 'signal-text', 'macro', 'process', 'second', 'no-span'):
        if case != 'unknown':
            header = {'macro': 'Too many open files', 'identifier-killed': 'cannot find value `killed` in this scope',
                      'panic': 'proc macro panicked: Too many open files (os error 24)'}.get(case, 'mismatched types')
            code = {'identifier-killed':'E0425', 'unsupported':'E9999'}.get(case, 'E0308')
            rendered = 'error[' + code + ']: ' + header + '\n  --> src/lib.rs:2:3\n'
            if case == 'signal-text':
                rendered += '2 | let x: u32 = "signal: 0";\n'
            span = dict(file_name='src/lib.rs', is_primary=True)
            event = dict(reason='compiler-message', manifest_path=os.path.join(os.getcwd(), 'Cargo.toml'),
                target=dict(kind=['lib']), message=dict(level='error', message=header, rendered=rendered,
                code=None if case in ('macro', 'panic') else dict(code=code), spans=[] if case == 'no-span' else [span]))
            print(json.dumps(event))
            if case == 'compile-and-ice':
                event['message'].update(level='error: internal compiler error', message='compiler failure')
                print(json.dumps(event))
        if case == 'rustc':
            print("Caused by: process didn't exit successfully: rustc (signal: 9, SIGKILL)", file=sys.stderr)
        if case == 'process':
            print('Caused by:', file=sys.stderr)
            print("  process didn't exit successfully: rustc (signal: 9, SIGKILL)", file=sys.stderr)
        if case == 'second':
            print('error: could not compile `second` (lib)', file=sys.stderr)
        print({'killed':'error: process did not exit (signal: 9, SIGKILL)', 'disk':'error: No space left on device',
               'io':'error: Input/output error', 'oom':'error: out of memory'}.get(case, ''), file=sys.stderr)
        print('error: could not compile `fixture` (lib) due to 1 previous error', file=sys.stderr)
        sys.exit(101)
    if case == 'network':
        print('download failed', file=sys.stderr)
        sys.exit(101)
    if case == 'peaks':
        with open(os.path.join(tmp, 'test'), 'wb') as file:
            file.write(bytes(2 * 1024**2))
    print('Starting 2 tests across 2 binaries', file=sys.stderr)
    if case == 'failure':
        print('No space left on device', file=sys.stderr)
    for name in ('alpha','beta'):
        if name == 'beta' and case == 'missing':
            break
        failed = case in ('failure', 'separator', 'failed-test-output-link') and name == 'alpha'
        for event in ('started','failed' if failed else 'ok'):
            text = 'assertion failed' + ('\u2028detail' if case in ('separator','on') else '')
            if case == 'failed-test-output-link':
                text += ' https://example.invalid/?signature=private'
            print(json.dumps(dict(type='test',event=event,name=name+'::lib$check',stdout=text), ensure_ascii=False))
        print(json.dumps(dict(type='suite',event='failed' if failed else 'ok',passed=int(not failed))))
    print(json.dumps(dict(type='test',event='ignored',name='beta::lib$skip')))
    print('Summary [ 0.001s]', file=sys.stderr)
    sys.exit(100 if case in ('failure', 'separator', 'failed-test-output-link') else 0)
'''


CHILD_CASE = """
import json, sys
from pathlib import Path
from scripts.aws_target.test_cargo_box import MEMORY_ROOT, run_fixture

source = Path(sys.argv[1])
report = run_fixture(source, json.load(sys.stdin))
if report['verdict'] == 'pass' and source.parent.name != 'allowed':
    tmp = Path(json.loads((source / 'environment').read_text())['TMPDIR'])
    assert tmp.parent == Path(MEMORY_ROOT)
    assert tmp.name not in {entry.name for entry in tmp.parent.iterdir()}
if source.parent.name in ('orphan', 'timeout', 'prepare-memory-output', 'prepare-timeout-output'):
    print((source / 'child').read_text())
print(json.dumps(report))
"""


def config_read_mounts() -> list[str]:
    """Keep the folder of each config read log visible in a sandbox that hides the shared memory folder."""
    folders = {str(Path(log).parent) for name in (CONF_READ_LOG, CONF_SHIFT_READ_LOG) if (log := os.environ.get(name))}
    return [word for folder in sorted(folders) for word in ('--bind', folder, folder)]


def run_fixture(source: Path, task: dict[str, object]) -> dict[str, object]:
    case = source.parent.name
    log = source.parent / 'gate.log'

    def memory(roots: set[int]) -> dict[int, float]:
        if case == 'prepare-memory-output':
            return dict.fromkeys(roots, 9000. if (source / 'printed').exists() else 0.)
        return dict.fromkeys(roots, 5120.)
    with (mock.patch.object(cargo_box, 'process_memory_mib', side_effect=memory)
          if case in ('memory', 'prepare-memory-output') else nullcontext()):
        limited = case in ('memory', 'timeout', 'prepare-memory-output', 'prepare-timeout-output')
        return cargo_box.run(source, task, log, debug=case != 'off', seconds=3 if limited else 30, memory_mib=8192)


class CargoBoxTests(unittest.TestCase):
    def test_local_packs(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        for name in ('guest', 'cargo'):
            repo = root / name
            repo.mkdir()
            _ = gate_source.git(repo, 'init', '-q')
            _ = (repo / name).write_text(name)
            _ = gate_source.git(repo, 'add', name)
            _ = gate_source.git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', name)
        repo = root / 'cargo'
        folder = root / 'attempt'
        folder.mkdir()
        tool = root / 'cargo-nextest'
        _ = tool.write_text('#!/bin/sh\necho cargo-nextest 0.9.143\n')
        tool.chmod(0o700)
        with mock.patch.dict(os.environ, BUILDLOG_UNIT='tools', PATH=str(root) + os.pathsep + os.environ['PATH']):
            task = cargo_box.request(repo, 'HEAD', folder, ['--workspace'], {}, guest=root / 'guest')
            with self.assertRaises(ValueError):
                _ = cargo_box.request(repo, 'HEAD', folder, ['--workspace', '--no-run'], {})
            for key, value in (('_KEY', 'private'), ('TEST_API_KEY', 'private'), ('TEST_URL', 'prefix https://example.invalid/?signature=private')):
                with self.assertRaisesRegex(ValueError, key) as refusal:
                    _ = cargo_box.request(repo, 'HEAD', root / key, ['--workspace'], {key: value}, guest=root / 'guest')
                self.assertNotIn('private', str(refusal.exception))
            failed = root / 'failed'
            failed.mkdir()
            archive_tree = gate_source.archive
            def pack_tree(tree: Path, directory: Path, commits: tuple[str, ...]) -> None:
                if tree == root / 'guest':
                    raise OSError('guest pack')
                archive_tree(tree, directory, commits)
            with mock.patch.object(gate_source, 'archive', side_effect=pack_tree), self.assertRaisesRegex(OSError, 'guest pack'):
                _ = cargo_box.request(repo, 'HEAD', failed, ['--workspace'], {}, guest=root / 'guest')
            self.assertFalse(list(failed.rglob(gate_source.SOURCE_ARCHIVE)))
        self.assertEqual(task['unit'], 'tools')
        self.assertEqual(task['cargo_commit'], gate_source.git(repo, 'rev-parse', 'HEAD'))
        self.assertEqual(task['cargo_tree'], gate_source.git(repo, 'rev-parse', 'HEAD^{tree}'))
        def download(name: str, destination: Path) -> None:
            pack = {'source': folder, 'cargo_source': folder / 'cargo'}[name]
            _ = shutil.copyfile(pack / gate_source.SOURCE_ARCHIVE, destination)

        links = {'commit': str(task['commit']), 'tree': str(task['tree']), 'origin': str(task['origin']),
                 'source_sha256': gate_source.archive_sha256(folder / gate_source.SOURCE_ARCHIVE)}
        guest = root / 'guest-box'
        guest.mkdir()
        checkout = gate_box.restore_current_files(guest, links, task, download)
        self.assertEqual((checkout / 'guest').read_text(), 'guest')
        with self.assertRaisesRegex(gate_box.GuestSourceRejected, 'checksum'):
            _ = gate_box.restore_current_files(guest, {**links, 'source_sha256': 'bad'}, task, download)

        def restore_cargo(box: Path, checksum: str) -> Path:
            box.mkdir()
            config = box / 'repo/config'
            config.mkdir(parents=True)
            _ = shutil.copyfile(Path(__file__).resolve().parents[2] / 'config/cloud_gate.conf', config / 'cloud_gate.conf')
            cargo_links = {'cargo_sha256': checksum, 'expires': '4102444800', 'module_time_limit_s': '30'}
            with mock.patch.object(cargo_box, 'run', return_value={}):
                _ = cargo_box.run_guest(box, task, cargo_links, download)
            return box / 'cargo/repo'

        cargo = restore_cargo(root / 'cargo-box', gate_source.archive_sha256(folder / 'cargo' / gate_source.SOURCE_ARCHIVE))
        self.assertEqual((cargo / 'cargo').read_text(), 'cargo')
        self.assertEqual(gate_source.git(cargo, 'remote'), '')
        with self.assertRaisesRegex(gate_box.GuestSourceRejected, 'checksum'):
            _ = restore_cargo(root / 'bad-cargo-box', 'bad')

    def test_programs_and_temporary_files_share_the_limit(self) -> None:
        program = """
from pathlib import Path
import os
from scripts.aws_target.cargo_box import CargoMemory
from scripts.aws_target.test_cargo_box import MEMORY_ROOT

root = Path(MEMORY_ROOT)
memory = CargoMemory(root, 3 * 1024**2, os.statvfs(root))
memory.check_capacity()
(root / 'temporary').write_bytes(bytes(2 * 1024**2))
try:
    memory.sample(2 * 1024**2)
except RuntimeError as error:
    print(error)
"""
        result = subprocess.check_output(['bwrap', '--bind', '/', '/', '--size', str(4 * 1024**2),
                                          '--tmpfs', MEMORY_ROOT, '--', sys.executable, '-c', program],
                                         cwd=Path(__file__).resolve().parents[2], text=True)
        self.assertRegex(result, r'Programs .* GiB, temporary files .* GiB, limit .* GiB')

    def test_memory_log_write_failure_keeps_the_preparation_error(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        source = root / 'repo'
        source.mkdir()
        (root / 'gate.log').mkdir()
        task = dict(cargo_commit='local', cargo_tree='tree', nextest_version='0.9.143',
                    arguments=['--workspace'], test_environment={})
        output = subprocess.check_output(['bwrap', '--bind', '/', '/', '--size', str(9 << 30), '--tmpfs', MEMORY_ROOT,
                                          *config_read_mounts(), '--bind', str(root), str(root), '--',
                                          sys.executable, '-c', CHILD_CASE, str(source)],
                                         cwd=Path(__file__).resolve().parents[2], input=json.dumps(task), text=True)
        report = ledger.mapping(cast(object, json.loads(output)))
        self.assertEqual(report['verdict'], 'error')
        self.assertIn(str(source / 'rust-toolchain.toml'), ledger.text(report, 'error'))

    def test_nextest(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        tool = root / 'tool'
        _ = tool.write_text('#!' + sys.executable + ' -IS\n' + TOOL)
        tool.chmod(0o700)
        for name in ('rustup', 'nix', 'curl', 'tar'):
            (root / name).symlink_to(tool)
        task: dict[str, object] = dict(attempt='fixture', commit='guest', tree='source', cargo_commit='local',
            cargo_tree='tree', nextest_version='0.9.143', arguments=['--workspace'], test_environment={'CASE': 'yes'})
        bwrap = shutil.which('bwrap')
        if not bwrap:
            self.fail('The Cargo memory tests require bubblewrap.')
        lost = cargo_box.outcome(root, task, {'status': 'machine-lost', 'reason': 'lost'})
        self.assertEqual(lost, cargo_box.NotRun('lost'))
        for case, verdict in (('absent', 'error'), ('capacity', 'error'), ('peaks', 'pass'),
                              ('off', 'pass'), ('on', 'pass'), ('prepare', 'error'), ('version', 'error'),
                              ('missing', 'error'), ('compile', 'fail'), ('failure', 'fail'), ('network', 'error'),
                              ('bare-killed', 'error'), ('bare-disk', 'error'), ('bare-io', 'error'),
                              ('bare-oom', 'error'), ('bare-process', 'error'), ('long', 'pass'), ('live', 'pass'),
                              ('label-overlap', 'error'), ('cut-overlap', 'error'),
                              ('link-overlap', 'error'), ('value-overlap', 'error'),
                              ('cut-utf8', 'error'), ('embedded-assignment', 'error'),
                              ('multiline', 'error'), ('repeated', 'error'), ('llvm', 'error'), ('rustc-llvm', 'error'),
                              ('killed', 'error'), ('disk', 'error'), ('unknown', 'error'), ('io', 'error'), ('oom', 'error'),
                              ('hook', 'pass'), ('fetch', 'error'), ('signal-text', 'fail'), ('macro', 'error'),
                              ('compile-and-ice', 'error'), ('unsupported', 'error'), ('final-record', 'error'),
                              ('compile-progress', 'fail'), ('identifier-killed', 'fail'), ('panic', 'error'), ('rustc', 'error'),
                              ('prepare-memory-output', 'error'), ('prepare-timeout-output', 'error'), ('hook-secret', 'error'),
                              ('nextest-stderr-link', 'pass'), ('failed-test-output-link', 'fail'),
                              ('process', 'error'), ('second', 'error'), ('no-span', 'error'),
                              ('separator', 'fail'), ('orphan', 'pass'), ('memory', 'error'),
                              ('locked', 'pass'), ('frozen', 'pass'), ('exact', 'pass'), ('timeout', 'error'), ('empty', 'error'), ('allowed', 'pass')):
            with self.subTest(case=case), mock.patch.dict(os.environ, PATH=str(root), SECRET='private',
                                                          LINK='https://example.invalid/?signature=private'):
                box = root / case
                address = f'unix:path={box}/bus'
                if case == 'on':
                    os.environ['DBUS_SESSION_BUS_ADDRESS'] = address
                else:
                    _ = os.environ.pop('DBUS_SESSION_BUS_ADDRESS', None)
                source = box / 'repo'
                source.mkdir(parents=True)
                _ = (source / 'rust-toolchain.toml').write_text('[toolchain]\nchannel="1.90.0"\ncomponents=["rustfmt"]')
                _ = (source / 'Cargo.toml').write_text('[package]\nname="fixture"')
                (source / 'src').mkdir()
                _ = (source / 'src/lib.rs').write_text('\nlet x: u32 = "signal: 0";\n')
                log = box / 'gate.log'
                task['arguments'] = ['--workspace', '--no-tests=warn'] if case == 'allowed' else ['--workspace']
                if case in ('locked', 'frozen'):
                    task['arguments'] = ['--' + case, '--workspace']
                if case == 'exact':
                    task['arguments'] = ['--workspace', '--', '--exact', 'check']
                task['test_environment'] = {'TEST_API_KEY': 'synthetic-received'} if case == 'hook-secret' else {'CASE': 'yes'}
                if case == 'label-overlap':
                    task['test_environment'] = {'TEST_API_KEY': 'KEY'}
                if case == 'cut-overlap':
                    task['test_environment'] = {'TOKEN': 'private-X', 'PASSWORD': 'Xé-end'}
                if case == 'link-overlap':
                    task['test_environment'] = {'TOKEN': 'https://example.invalid/'}
                if case == 'value-overlap':
                    task['test_environment'] = {'TOKEN': 'left-middle', 'PASSWORD': 'middle-right'}
                if case == 'cut-utf8':
                    task['test_environment'] = {'TEST_API_KEY': 'private-é-end'}
                if case == 'embedded-assignment':
                    task['test_environment'] = {'TEST_API_KEY': 'first-private TOKEN=second-private'}
                if case == 'repeated':
                    task['test_environment'] = {'TEST_API_KEY': 'e\n'*30}
                if case in ('multiline', 'prepare-timeout-output'):
                    task['test_environment'] = {'TEST_API_KEY': 'first-private\nsecond-private'}
                # The size caps the mount. Only the pages that the tool writes use memory.
                size = (1 if case == 'capacity' else 9) << 30
                # A mounted log folder makes the memory folder. The absent case must not have it.
                mount = (['--tmpfs', '/dev', '--dev-bind', '/dev/null', '/dev/null', '--unsetenv', CONF_READ_LOG]
                         if case == 'absent' else ['--size', str(size), '--tmpfs', MEMORY_ROOT, *config_read_mounts()])
                tools = Path('/dev') / root.name if case == 'absent' else root
                child = subprocess.run([bwrap, '--bind', '/', '/', *mount, '--bind', str(root), str(tools),
                                        '--setenv', 'PATH', str(tools), '--', sys.executable, '-c',
                                        CHILD_CASE, str(tools / case / 'repo')],
                                       cwd=Path(__file__).resolve().parents[2], input=json.dumps(task), text=True,
                                       stdout=subprocess.PIPE, check=True, timeout=60)
                if case in ('orphan', 'timeout', 'prepare-memory-output', 'prepare-timeout-output'):
                    pid = int(child.stdout.splitlines()[0])
                    self.assertGreater(pid, 0)
                    self.assertFalse(Path(f'/proc/{pid}').exists())
                    if case == 'timeout':
                        status = Path(f'/proc/{pid}/stat')
                        if status.exists():
                            self.assertEqual(status.read_text().split()[2], 'Z')
                report = ledger.mapping(cast(object, json.loads(child.stdout.splitlines()[-1])))
                if case == 'peaks':
                    self.assertRegex(log.read_text(), r'Cargo memory bytes tmp_peak=2097152 root_size=9663676416 program_peak=[1-9][0-9]*')
                if case == 'capacity':
                    self.assertIn(f'{MEMORY_ROOT} has 1 GiB free', str(report['error']))
                    self.assertIn('limit is 8 GiB', str(report['error']))
                if case == 'absent':
                    self.assertIn(MEMORY_ROOT, str(report['error']))
                if case == 'prepare':
                    self.assertEqual(log.read_text().count('Cargo memory bytes'), 1)
                if case == 'long':
                    text = log.read_text()
                    self.assertTrue('a'*65530 + ' TEST_API_KEY =[redacted]' in text)
                    self.assertTrue('b'*65530 + ' [redacted] end' in text)
                    self.assertTrue('Shell startup\n' + 'c'*65536 + '\n' in text)
                    with self.subTest(record='unicode'):
                        self.assertTrue(' TOKEN_β=[redacted]' in text)
                    with self.subTest(record='invalid'):
                        self.assertTrue('k'*65535 + '\ufffd\ufffd\n' in text)
                    self.assertTrue('\n' + 'KEY_'*262144 + '\n' in text)
                    with self.subTest(record='limit'):
                        self.assertTrue('z'*1048576 + '\n[record over 1 MiB omitted]\n' in text)
                        self.assertFalse('omit-me' in text)
                    self.assertTrue('https://'*2048 + ' plain' in text)
                    self.assertNotIn('synthetic-nix', text)
                if case == 'label-overlap':
                    self.assertIn('TEST_API_[redacted]=[redacted]', log.read_text().splitlines())
                if case == 'link-overlap':
                    self.assertIn('[redacted] after', log.read_text().splitlines())
                if case in ('cut-overlap', 'value-overlap'):
                    self.assertIn('[redacted]', log.read_text().splitlines())
                if case == 'cut-utf8':
                    self.assertNotIn('private-', log.read_text())
                    self.assertIn('[redacted]', log.read_text().splitlines())
                if case == 'embedded-assignment':
                    self.assertNotIn('first-private', log.read_text())
                    self.assertNotIn('second-private', log.read_text())
                    self.assertIn('[redacted]', log.read_text().splitlines())
                if case == 'disk':
                    self.assertEqual(log.read_text().count('error: No space left on device'), 1)
                if case == 'repeated':
                    self.assertLess(log.stat().st_size, 256)
                if case == 'prepare-timeout-output':
                    self.assertNotIn('first-priv', log.read_text())
                    self.assertIn('Nix stopped during setup\n[redacted]\n', log.read_text())
                if case == 'live':
                    self.assertEqual(log.read_text().count('Live detail'), 1)
                if case == 'multiline':
                    self.assertNotIn('synthetic-nix', log.read_text())
                    self.assertNotIn('first-private', log.read_text())
                    self.assertNotIn('second-private', log.read_text())
                    self.assertTrue('d'*65531 + ' [redacted]\n[redacted] end' in log.read_text())
                    self.assertTrue('[redacted] trailing detail' in log.read_text())
                    self.assertIn('[redacted] after', log.read_text())
                    self.assertNotIn('example.invalid', log.read_text())
                if case == 'memory':
                    self.assertIn('memory limit', str(report['error']))
                    self.assertGreaterEqual(int(str(report['memory_peak_bytes'])), 10 * 1024**3)
                if case in ('locked', 'frozen', 'allowed', 'off', 'exact'):
                    prefix = [] if case in ('locked', 'frozen') else ['--locked']
                    if case != 'allowed':
                        prefix.extend(['--no-tests', 'fail'])
                    prefix.extend(['--cargo-message-format', 'json'])
                    self.assertEqual(json.loads((source / 'arguments').read_text()), ['nextest', 'run', *prefix,
                        '--color', 'never', '--message-format', 'libtest-json', '--message-format-version', '0.1',
                        *task['arguments']])
                self.assertEqual(report['verdict'], verdict, (report, log.read_text()))
                if case in ('prepare-memory-output', 'prepare-timeout-output'):
                    self.assertIn('memory limit' if case == 'prepare-memory-output' else 'time limit', str(report['error']))
                    self.assertIn('Nix stopped during setup', log.read_text())
                    self.assertIn('Nix detail', log.read_text())
                    for marker in ('Nix stopped during setup', 'Nix detail'):
                        self.assertEqual(log.read_text().count(marker), 1)
                        self.assertLess(log.read_text().index(marker), log.read_text().index(str(report['error'])))
                if case == 'final-record':
                    self.assertEqual(log.read_text().count('Final detail'), 1)
                if case == 'compile-and-ice':
                    self.assertIn('compiler failure', str(report['error']))
                if case == 'hook-secret':
                    self.assertIn('Shell failure', log.read_text())
                    self.assertNotIn('synthetic-example', log.read_text())
                    self.assertNotIn('synthetic-received', log.read_text())
                if case == 'nextest-stderr-link':
                    self.assertIn('Test warning', log.read_text())
                if case in ('panic', 'rustc'):
                    self.assertIn('os error 24' if case == 'panic' else 'SIGKILL', str(report['error']))
                self.assertNotIn('signature=', log.read_text())
                if case in ('prepare', 'hook', 'fetch'):
                    self.assertNotIn('signature=', log.read_text())
                    self.assertIn('Fetch failed' if case == 'fetch' else 'Shell detail', log.read_text())
                if case == 'prepare':
                    self.assertLess(log.read_text().index('Missing system library'), log.read_text().index('nix failed'))
                if case == 'signal-text':
                    self.assertIn('signal: 0', log.read_text())
                result = cargo_box.read_result({**task, **report}, task)
                if verdict == 'pass':
                    self.assertIsInstance(result, cargo_box.Passed)
                    self.assertIn('Shell startup', log.read_text())
                    if case == 'allowed':
                        self.assertEqual(report['passed'], 0)
                        continue
                    self.assertEqual(report['crates'], {'alpha': dict(passed=1, failed=0, skipped=0),
                                                        'beta': dict(passed=1, failed=0, skipped=1)})
                    env = ledger.mapping(cast(object, json.loads((source / 'environment').read_text())))
                    if case == 'on':
                        self.assertEqual(env['DBUS_SESSION_BUS_ADDRESS'], address)
                    else:
                        self.assertNotIn('DBUS_SESSION_BUS_ADDRESS', env)
                    self.assertEqual(env.get('CARGO_PROFILE_DEV_DEBUG'), '0' if case == 'off' else None)
                    for key in ('HOME', 'RUSTUP_HOME', 'CARGO_HOME', 'CARGO_TARGET_DIR'):
                        self.assertEqual(env[key], str(box / key))
                    self.assertEqual((env['CASE'], env['LIBRARY_PATH']), ('yes', 'fixture'))
                    self.assertNotIn('build-tool-tripwires', str(env['PATH']))
                    self.assertFalse({'SECRET', 'LINK'} & env.keys())
                    self.assertNotIn('signature=', log.read_text())
                elif verdict == 'fail':
                    self.assertIsInstance(result, cargo_box.Failed)
                    if case in ('separator', 'failed-test-output-link'):
                        self.assertEqual(report['failed'], 1)
                        self.assertIn('assertion failed', log.read_text())
                        continue
                    self.assertIn('assertion failed' if case == 'failure' else 'could not compile', log.read_text())
                else:
                    self.assertIsInstance(result, cargo_box.NotRun)
                    self.assertIsInstance(result, cargo_box.GuestError)
                    if case == 'timeout':
                        self.assertIn('time limit', str(report['error']))
