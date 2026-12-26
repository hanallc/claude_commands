"""A long temporary root cannot lengthen a fixture's Unix socket path."""
from __future__ import annotations

import os
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.lib import build_folders, conf
from scripts.lib.socket_test_support import (
    PARENT, ShortSocketDirectory, ShortUnixSocket, browser_socket_environment, checkout_socket_directory,
    shared_socket_directory, short_socket_directory, socket_address, socket_parent,
)
from scripts.lint.memory_test_support import config_environment, write_config_fixture


def leave_browser_folder(system_root: Path) -> Path:
    allocate = (
        "import os, sys\nfrom pathlib import Path\n"
        "from scripts.lib.socket_test_support import ShortSocketDirectory\n"
        "folder = ShortSocketDirectory('browser-', system_root=Path(sys.argv[1]))\n"
        "print(folder.name, flush=True)\nos._exit(0)\n"
    )
    return Path(subprocess.run([sys.executable, "-c", allocate, str(system_root)], check=True, capture_output=True,
                               text=True, cwd=Path(__file__).resolve().parents[2]).stdout.strip())


class ShortSocketDirectoryTests(unittest.TestCase):
    def test_socket_address_counts_encoded_bytes_and_the_nul(self) -> None:
        parent = Path("/")
        leaf = "é" * 50 + "x"
        self.assertEqual(socket_address(parent, leaf), parent / leaf)
        longer = leaf + "x"
        with self.assertRaisesRegex(ValueError, "104 bytes including NUL") as refused:
            _ = socket_address(parent, longer)
        self.assertIn(str(parent / longer), str(refused.exception))

    def test_short_socket_binds_under_a_40_byte_system_root(self) -> None:
        with short_socket_directory() as directory:
            root = Path(directory) / ("x" * (39 - len(os.fsencode(directory))))
            root.mkdir()
            self.assertEqual(len(os.fsencode(root)), 40)
            config = Path(directory) / "config"
            _ = config_environment(config)
            _ = write_config_fixture(config / "build_folders.conf", f"roots.system={root}\n")
            with patch.dict(os.environ, {"CONF_DIR": str(config)}), ShortUnixSocket() as listener:
                address = listener.bind_socket()
                self.assertEqual(address.name, "s")
                self.assertEqual(address.parent.parent, root / PARENT)
                self.assertTrue(address.is_socket())
            self.assertEqual(list((root / PARENT).iterdir()), [])

    def test_browser_socket_refuses_a_long_root_and_releases_its_folder(self) -> None:
        with shared_socket_directory() as directory:
            root = Path(directory) / ("x" * 80)
            root.mkdir()
            config = Path(directory) / "config"
            _ = config_environment(config)
            _ = write_config_fixture(config / "build_folders.conf", f"roots.system={root}\n")
            with patch.dict(os.environ, {"CONF_DIR": str(config)}):
                with self.assertRaisesRegex(ValueError, r"SingletonSocket: Unix socket address uses [0-9]+ bytes"):
                    with browser_socket_environment():
                        self.fail("the browser accepted an address above its limit")
            self.assertEqual(list((root / PARENT).iterdir()), [])

    def test_socket_parent_uses_current_build_folder_configuration(self) -> None:
        with shared_socket_directory() as directory:
            root = Path(directory)
            config = root / "build_folders.conf"
            _ = config_environment(root)
            with patch.dict(os.environ, {"CONF_DIR": str(root)}):
                for name in ("first", "second"):
                    parent = root / name
                    parent.mkdir()
                    _ = write_config_fixture(config, f"roots.system={parent}\n")
                    with short_socket_directory() as socket_directory:
                        path = Path(socket_directory)
                        self.assertEqual(path.parent, parent / PARENT)
                        with socket.socket(socket.AF_UNIX) as listener:
                            listener.bind(str(path / "s"))
                    self.assertFalse(path.exists())

    def test_checkout_folder_ignores_a_fixture_without_folder_settings(self) -> None:
        checkout = conf.repository_root() / "config" / "build_folders.conf"
        system = Path(conf.read(checkout).text("roots.system")).expanduser()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = root / "config"
            fixture.mkdir()
            _ = (fixture / "build_folders.conf").write_text("", encoding="utf-8")
            # A read of the home configuration gives this other root.
            home = root / "home"
            _ = write_config_fixture(home / ".claude/config/build_folders.conf", f"roots.system={root}\n")
            with patch.dict(os.environ, {"CONF_DIR": str(fixture), "HOME": str(home)}):
                with checkout_socket_directory() as socket_directory:
                    self.assertEqual(Path(socket_directory).parent, system / PARENT)
                    self.assertEqual(os.environ["CONF_DIR"], str(fixture))
                self.assertFalse(Path(socket_directory).exists())
            self.assertFalse((root / PARENT).exists())

    def test_socket_binds_with_long_tmpdir_and_private_folder_is_removed(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            long_tmpdir = Path(root) / ("long-session-" * 8)
            long_tmpdir.mkdir()
            self.assertGreater(len(os.fsencode(long_tmpdir)), 108)
            configuration = Path(root) / "config"
            _ = config_environment(configuration)
            _ = write_config_fixture(configuration / "build_folders.conf", "roots.system=/tmp\n")
            with (patch.dict(os.environ, {"TMPDIR": str(long_tmpdir), "CONF_DIR": str(configuration)}),
                  patch.object(tempfile, "tempdir", None)):
                self.assertEqual(tempfile.gettempdir(), str(long_tmpdir))
                with short_socket_directory() as directory:
                    folder = Path(directory)
                    self.assertEqual(folder.parent, Path("/tmp") / PARENT)
                    self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
                    path = folder / "s"
                    self.assertLess(len(os.fsencode(path)), 108)
                    with socket.socket(socket.AF_UNIX) as listener:
                        listener.bind(str(path))
                        self.assertTrue(path.is_socket())
                self.assertFalse(folder.exists())

    def test_a_new_folder_removes_the_free_folders_a_killed_run_left(self) -> None:
        with shared_socket_directory() as directory:
            root = Path(directory)
            config = root / "build_folders.conf"
            _ = config_environment(root)
            _ = write_config_fixture(config, f"roots.system={root}\n")
            killed = ("from scripts.lib.socket_test_support import short_socket_directory\n"
                      "import os\nfolder = short_socket_directory()\nprint(folder.name, flush=True)\nos._exit(0)\n")
            with patch.dict(os.environ, {"CONF_DIR": str(root)}):
                left = Path(subprocess.run([sys.executable, "-c", killed], check=True, capture_output=True,
                                           text=True, cwd=Path(__file__).resolve().parents[2]).stdout.strip())
                self.assertTrue(left.is_dir())
                with short_socket_directory() as held:
                    self.assertFalse(left.exists())
                    self.assertFalse(left.with_name(left.name + ".lease.json").exists())
                    build_folders.sweep_temporary_build_folders(Path(held).parent, wait=False)
                    self.assertTrue(Path(held).is_dir())

    def test_socket_sweep_uses_the_selected_parent_outside_the_fixture_root(self) -> None:
        with shared_socket_directory() as directory:
            root = Path(directory)
            system = root / "system"
            fixture = root / "fixture"
            system.mkdir()
            fixture.mkdir()
            config = fixture / "config"
            _ = config_environment(config)
            _ = write_config_fixture(config / "build_folders.conf", f"roots.system={fixture}\n")
            with (patch.dict(os.environ, {"CONF_DIR": str(config), "TMPDIR": str(fixture)}),
                  patch.object(tempfile, "tempdir", None)):
                left = leave_browser_folder(system)
                self.assertTrue(left.is_dir())
                with ShortSocketDirectory("browser-", system_root=system) as held:
                    self.assertEqual(Path(held).parent, system / PARENT)
                    self.assertFalse(left.exists())
                    self.assertFalse(left.with_name(left.name + ".lease.json").exists())
                    self.assertTrue(Path(held).is_dir())

    def test_socket_sweep_does_not_follow_a_parent_symlink(self) -> None:
        with shared_socket_directory() as directory:
            root = Path(directory)
            system = root / "system"
            other = root / "other"
            system.mkdir()
            other.mkdir()
            left = leave_browser_folder(other)
            self.assertTrue(left.is_dir())
            (system / PARENT).symlink_to(left.parent, target_is_directory=True)
            _ = socket_parent(system)
            self.assertTrue(left.is_dir())
            self.assertTrue(left.with_name(left.name + ".lease.json").is_file())

    def test_one_process_shares_a_held_folder_and_removes_it_at_its_end(self) -> None:
        probe = """import os, stat, sys
from pathlib import Path
from scripts.lib import build_folders
from scripts.lib.socket_test_support import shared_socket_directory
with shared_socket_directory() as first, shared_socket_directory() as second:
    one, two = Path(first), Path(second)
    held = one.parent
    assert one != two and two.parent == held
    assert stat.S_IMODE(one.stat().st_mode) == stat.S_IMODE(held.stat().st_mode) == 0o700
    (one / "s").touch()
    assert list(two.iterdir()) == []
assert not one.exists() and not two.exists()
child = os.fork()
if child == 0:
    with shared_socket_directory() as other:
        assert Path(other).parent != held
    sys.exit(0)
assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 0
assert list(held.iterdir()) == [] and build_folders.build_folder_state(held) == "held"
with shared_socket_directory() as third:
    assert Path(third).parent == held
print(held)
"""
        with shared_socket_directory() as directory:
            root = Path(directory)
            _ = config_environment(root)
            _ = write_config_fixture(root / "build_folders.conf", f"roots.system={root}\n")
            with patch.dict(os.environ, {"CONF_DIR": str(root)}):
                result = subprocess.run([sys.executable, "-c", probe], check=False, capture_output=True, text=True,
                                        cwd=Path(__file__).resolve().parents[2])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(Path(result.stdout.strip()).parent, root / PARENT)
            self.assertEqual(list((root / PARENT).iterdir()), [])

    def test_one_process_sweeps_a_parent_once(self) -> None:
        with shared_socket_directory() as directory:
            root = Path(directory)
            config = root / "build_folders.conf"
            _ = config_environment(root)
            _ = write_config_fixture(config, f"roots.system={root}\n")
            with (patch.dict(os.environ, {"CONF_DIR": str(root)}),
                  patch.object(build_folders, "sweep_temporary_build_folders") as sweep):
                for _ in range(3):
                    with short_socket_directory():
                        pass
            sweep.assert_called_once_with(root / PARENT, wait=False, root=root)


if __name__ == "__main__":
    _ = unittest.main()
