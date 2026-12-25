"""Check the cargo-style pack without a Cargo build or a live Nix store."""
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from scripts.aws_target import gate_box, gate_source
from scripts.build_targets import target_config
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture


class StyleToolsTests(unittest.TestCase):
    def test_paired_pins(self) -> None:
        from scripts.aws_target import style_tools

        repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = gate_source.git(repo, 'init', '-q')
        config = repo / 'config' / 'style_reader.conf'
        config.parent.mkdir()

        def revision(pin: str) -> str:
            _ = config.write_text(f'{style_tools.KEY}={pin}\n')
            _ = gate_source.git(repo, 'add', '.')
            _ = gate_source.git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                                'commit', '-qm', 'fixture')
            return gate_source.git(repo, 'rev-parse', 'HEAD')

        _ = gate_source.git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                            'commit', '-qm', 'old', '--allow-empty')
        old = gate_source.git(repo, 'rev-parse', 'HEAD')
        base = revision('a' * 40)
        changed = revision('b' * 40)
        self.assertIsNone(style_tools.pin(repo, old))
        with self.assertRaisesRegex(ValueError, style_tools.KEY):
            _ = style_tools.commits(repo, old)
        self.assertEqual(style_tools.commits(repo, changed, old), {'style': 'b' * 40, 'style_base': None})
        _ = config.write_text(f'{style_tools.KEY}={"c" * 40}\n')
        with mock.patch.object(style_tools, 'pack') as prepare:
            style_tools.prepare_gate(repo)
            prepare.assert_called_once_with(target_config.ssh_target_state_directory('aws'), 'b' * 40)
        self.assertEqual(style_tools.commits(repo, changed, base), {'style': 'b' * 40, 'style_base': 'a' * 40})
        self.assertEqual(style_tools.commits(repo, base, base), {'style': 'a' * 40})

    def test_one_pack_per_commit(self) -> None:
        from scripts.aws_target import style_tools

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = root / 'config'
        _ = write_config_fixture(config / 'cloud_gate.conf', 'git_network_timeout_s=17\n')
        self.enterContext(mock.patch.dict(os.environ, {'CONF_DIR': str(config)}))
        repo = root / 'cargo-liner'
        repo.mkdir()
        _ = gate_source.git(repo, 'init', '-q')
        _ = (repo / 'source').write_text('saved')
        _ = gate_source.git(repo, 'add', 'source')
        _ = gate_source.git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                            'commit', '-qm', 'fixture')
        commit = gate_source.git(repo, 'rev-parse', 'HEAD')
        _ = (repo / 'source').write_text('dirty')
        state = root / 'state'
        state.mkdir()
        tools = root / 'tools'
        tools.mkdir()
        for name, body in {
            'nix-store': 'case "$1" in -q) echo "$3";; --export) echo closure;; --import) grep -qx closure;; *) exit 1;; esac',
            'readelf': 'echo " (RUNPATH) Library runpath: [/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-stub/lib]"',
            'build': 'cp source "$1/cargo-style" && cp source "$1/libcargo_style_ticket.so" && chmod +x "$1/cargo-style"',
        }.items():
            path = tools / name
            _ = path.write_text('#!/bin/sh\n' + body + '\n')
            path.chmod(0o755)
        calls: list[Path] = []

        def build(source: Path, output: Path) -> None:
            calls.append(source)
            _ = subprocess.run([tools / 'build', output], cwd=source, check=True)

        barrier = threading.Barrier(2)

        def caller() -> Path:
            _ = barrier.wait(timeout=TEST_HANG_GUARD_SECS)
            return style_tools.pack(state, commit, repo, builder=build)

        def fail(_source: Path, _output: Path) -> None:
            raise ValueError('cargo-style build failed: fixture')

        @contextmanager
        def scratch(_word: str) -> Generator[Path]:
            with tempfile.TemporaryDirectory(dir=root) as folder:
                yield Path(folder)

        with (mock.patch.dict(os.environ, {'PATH': str(tools) + os.pathsep + os.environ['PATH']}),
              mock.patch('scripts.lib.scratch.temporary_folder', side_effect=scratch),
              ThreadPoolExecutor(max_workers=2) as pool):
            with (mock.patch.object(subprocess, 'run', side_effect=[subprocess.CompletedProcess(['git'], 1),
                       subprocess.TimeoutExpired(['git', 'fetch'], 60)]) as git,
                  self.assertRaisesRegex(ValueError, 'timed out')):
                _ = style_tools.pack(state, commit, repo, builder=fail)
            git.assert_called_with(['git', '--no-replace-objects', '-C', str(repo), 'fetch', '--no-tags', 'origin', commit],
                                   check=True, timeout=17)
            with self.assertRaisesRegex(ValueError, 'cargo-style build failed: fixture'):
                _ = style_tools.pack(state, commit, repo, builder=fail)
            self.assertFalse(list(state.rglob('*.tar.gz')))
            first, second = pool.submit(caller), pool.submit(caller)
            pack = first.result()
            self.assertEqual(pack, second.result())
            self.assertEqual(len(calls), 1)
            self.assertFalse(calls[0].exists())
            self.assertIn(commit, pack.name)
            self.assertEqual(pack.parent, state / 'cargo-style')
            self.assertTrue(pack.with_suffix('.lock').exists())
            self.assertEqual(pack.read_bytes()[8], 2)
            for digest in ('0' * 64, sha256(pack.read_bytes()).hexdigest()):
                target = root / digest
                if digest != '0' * 64:
                    target.mkdir()
                    _ = (target / 'old').touch()
                result = subprocess.run(['bash', '-ec', gate_box.STYLE_INSTALL, 'install', pack, digest, target],
                                        capture_output=True, text=True)
                if digest == '0' * 64:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('sha256', result.stderr)
                    self.assertFalse(target.exists())
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertFalse((target / 'old').exists())
                    for name in ('cargo-style', 'libcargo_style_ticket.so'):
                        self.assertEqual((target / name).read_text(), 'saved')
