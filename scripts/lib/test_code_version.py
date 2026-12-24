"""Check which installed Python sources affect the code version."""
import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from scripts.lib import code_version
from scripts.lib.file_module import load_file_module


class CodeVersionTests(unittest.TestCase):
    def test_source_version_tracks_only_listed_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            listed = root / 'listed.py'
            unlisted = root / 'unlisted.py'
            _ = listed.write_text('value = 1\n')
            _ = unlisted.write_text('value = 1\n')
            paths = ('listed.py',)
            original = code_version.source_version(root, paths)

            _ = unlisted.write_text('value = 2\n')
            self.assertEqual(code_version.source_version(root, paths), original)

            _ = listed.write_text('value = 2\n')
            self.assertNotEqual(code_version.source_version(root, paths), original)

    def test_installed_sources_reuse_the_digest_until_a_file_changes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "service.py"
            _ = path.write_text("old")
            stamp = path.stat().st_mtime_ns
            sources = code_version.InstalledSources((path.name,))
            with mock.patch.object(code_version, "source_version", wraps=code_version.source_version) as digest:
                original = sources.version(root)
                self.assertEqual(sources.version(root), original)
                digest.assert_called_once()
                replacement = root / "replacement"
                _ = replacement.write_text("new")
                os.utime(replacement, ns=(stamp, stamp))
                _ = replacement.replace(path)
                self.assertNotEqual(sources.version(root), original)
                path.unlink()
                self.assertEqual(sources.version(root), "")

    def test_loaded_source_paths_lists_only_modules_under_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'source'
            inside = root / 'nested' / 'inside.py'
            outside = root.with_name('source-other') / 'outside.py'
            for name, path in (('code_version_fixture_inside', inside), ('code_version_fixture_outside', outside)):
                path.parent.mkdir(parents=True)
                _ = path.write_text('value = 1\n')
                self.addCleanup(sys.modules.pop, name, None)
                _ = load_file_module(name, path)

            self.assertEqual(code_version.loaded_source_paths(root), ('nested/inside.py',))

    def test_changed_since_detects_a_later_write(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / 'listed.py'
            paths = ('listed.py',)
            started_at_ns = 1_700_000_000_000_000_000
            _ = path.write_text('value = 1\n')
            os.utime(path, ns=(started_at_ns, started_at_ns))
            self.assertFalse(code_version.changed_since(root, paths, started_at_ns))

            _ = path.write_text('value = 2\n')
            written_at_ns = started_at_ns + 10_000_000_000
            os.utime(path, ns=(written_at_ns, written_at_ns))
            self.assertTrue(code_version.changed_since(root, paths, started_at_ns))
