"""Check configuration writes used by the queue fixtures."""

from pathlib import Path
import stat
import tempfile
import unittest

from scripts.build_queue.queue_fixture import write_memory_config
from scripts.lint.memory_test_support import write_config_fixture


class ConfigWriteTests(unittest.TestCase):
    def test_fixture_config_writers_preserve_symbolic_links(self) -> None:
        key = "program_first_peak_gib.cargo"
        for writer in (write_memory_config, write_config_fixture):
            with self.subTest(writer=writer.__name__), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                link = folder / "build_admission.conf"
                target = folder / "private" / link.name
                target.parent.mkdir()
                _ = target.write_text(f"[memory]\n# range: 1..32\n{key}=12\n", encoding="utf-8")
                target.chmod(0o640)
                link.symlink_to(target.relative_to(folder))

                if writer is write_memory_config:
                    write_memory_config(link, **{key: "14"})
                else:
                    written = write_config_fixture(link, f"{key}=14\n")
                    self.assertEqual(written, len(link.read_text(encoding="utf-8")))

                self.assertIn(f"{key}=14", target.read_text(encoding="utf-8").splitlines())
                self.assertTrue(link.is_symlink())
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
