"""Check the dataclass code cache and the tmp sweep list for vetted manual removal."""
from __future__ import annotations

from collections.abc import Callable
import marshal
import os
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import CodeType
from typing import cast
import unittest
from unittest import mock

from scripts.lib.python_startup import sitecustomize as startup
from scripts.lint import tmp_sweep
from scripts.lib import removal_guard


ROOT = Path(__file__).resolve().parents[2]
SOURCE = "def __create_fn__():\n def __init__(self, a: int) -> None:\n  self.a = a\n return (__init__,)"
DAY = 86400
# The child records each source that dataclasses gives its exec, and compiles it with no cache.
ACTIVE_CHECK = """
import builtins, dataclasses, inspect
installed = getattr(dataclasses, "exec", None)
sources = []
def record(source, globals_, locals_):
    sources.append(source)
    builtins.exec(compile(source, "<string>", "exec", 0, dont_inherit=True), globals_, locals_)
dataclasses.exec = record
@dataclasses.dataclass(frozen=True)
class Probe:
    value: int
print(getattr(installed, "__name__", ""), len(sources), Probe(1).value)
assert Probe.__doc__ == Probe.__name__
assert tuple(field.name for field in dataclasses.fields(Probe)) == ("value",)
assert Probe(1) == Probe(1) and Probe(1) != Probe(2)
assert repr(Probe(1)) == "Probe(value=1)"
assert Probe.__match_args__ == ("value",)
assert tuple(inspect.signature(Probe).parameters) == ("value",)
assert all(vars(dataclasses.inspect)[name] is value for name, value in vars(inspect).items() if name != "signature")

@dataclasses.dataclass
class Documented:
    "Keep this text."
assert Documented.__doc__ == "Keep this text."
"""


def fresh() -> CodeType:
    return compile(SOURCE, "<string>", "exec", 0, dont_inherit=True)


def init_annotations(code: CodeType) -> dict[str, object]:
    """Run the generated source and return the annotations of its __init__."""
    namespace: dict[str, object] = {}
    exec(code, {}, namespace)
    create = cast(Callable[[], tuple[Callable[..., None]]], namespace["__create_fn__"])
    return cast(dict[str, object], getattr(create()[0], "__annotations__"))


def cache(test: unittest.TestCase) -> tuple[str, str]:
    """Make a 0700 cache root for test; return it and the folder of this Python."""
    temporary = tempfile.TemporaryDirectory()
    test.addCleanup(temporary.cleanup)
    root = os.path.join(temporary.name, "cache")
    os.mkdir(root, 0o700)
    return root, startup.dataclass_code_folder(root)


class DataclassCodeTests(unittest.TestCase):
    def test_the_startup_hook_gives_dataclasses_the_cached_exec_on_this_python(self) -> None:
        # A gate shell can turn the cache off; the child checks the hook with the cache on.
        environment = {name: value for name, value in os.environ.items()
                       if name != "CLAUDE_DISABLE_DATACLASS_CODE_CACHE"}
        result = subprocess.run([str(ROOT / "scripts/lib/py"), "-c", ACTIVE_CHECK], cwd=ROOT, env=environment,
                                capture_output=True, text=True, check=False, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), [startup.dataclass_exec.__name__, "1", "1"])

    def test_a_child_with_a_private_root_writes_its_entries_only_there(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name) / "cache"
        environment = {name: value for name, value in os.environ.items()
                       if name != "CLAUDE_DISABLE_DATACLASS_CODE_CACHE"}
        environment[startup.DATACLASS_CODE_ROOT_ENV] = str(root)
        check = ("import dataclasses, sitecustomize\n@dataclasses.dataclass(frozen=True)\nclass Probe:\n"
                 " value: int\nprint(sitecustomize.dataclass_code_root(), Probe(1).value)")
        result = subprocess.run([str(ROOT / "scripts/lib/py"), "-c", check], cwd=ROOT, env=environment,
                                capture_output=True, text=True, check=False, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), [str(root), "1"])
        self.assertEqual(root.stat().st_mode & 0o777, 0o700)
        self.assertTrue(any((root / sys.implementation.cache_tag).iterdir()))

    def test_a_cached_entry_equals_a_fresh_compile_without_the_hook_future_flags(self) -> None:
        _, folder = cache(self)
        first = startup.dataclass_code(SOURCE, folder)
        second = startup.dataclass_code(SOURCE, folder)
        self.assertEqual(len(os.listdir(folder)), 1)
        for code in (first, second):
            self.assertEqual(code, fresh())
            self.assertEqual(code.co_filename, "<string>")
            self.assertIs(init_annotations(code)["a"], int)

    def test_a_truncated_or_corrupt_entry_compiles_again_and_replaces_the_file(self) -> None:
        _, folder = cache(self)
        _ = startup.dataclass_code(SOURCE, folder)
        [entry] = (Path(folder) / name for name in os.listdir(folder))
        whole = entry.read_bytes()
        for broken in (whole[: len(whole) // 2], b"not marshal", marshal.dumps("text")):
            _ = entry.write_bytes(broken)
            self.assertEqual(startup.dataclass_code(SOURCE, folder), fresh())
            self.assertEqual(entry.read_bytes(), whole)

    def test_a_read_refreshes_an_entry_older_than_a_day(self) -> None:
        _, folder = cache(self)
        _ = startup.dataclass_code(SOURCE, folder)
        [entry] = (os.path.join(folder, name) for name in os.listdir(folder))
        old = time.time() - 2 * DAY
        os.utime(entry, (old, old))
        _ = startup.dataclass_code(SOURCE, folder)
        self.assertGreater(os.stat(entry).st_mtime, old + DAY)

    def test_a_root_another_user_can_open_or_does_not_own_turns_the_cache_off(self) -> None:
        root, _ = cache(self)
        self.assertTrue(startup.dataclass_code_usable(root, os.getuid()))
        self.assertFalse(startup.dataclass_code_usable(root, os.getuid() + 1))
        os.chmod(root, 0o750)
        self.assertFalse(startup.dataclass_code_usable(root, os.getuid()))
        self.assertEqual(startup.dataclass_code_folder(root), "")

    def test_the_prune_lists_unread_entries_and_keeps_the_cache(self) -> None:
        root, folder = cache(self)
        _ = startup.dataclass_code(SOURCE, folder)
        old_python = os.path.join(root, "cpython-0")
        os.mkdir(old_python, 0o700)
        unread = os.path.join(old_python, "unread")
        Path(unread).touch()
        now = time.time()
        os.utime(unread, (now - 15 * DAY, now - 15 * DAY))
        fixture = Path(root).parent
        home = fixture / "home"
        home.mkdir()
        top = fixture / "build"
        top.mkdir()
        _ = (fixture / "build_folders.conf").write_text(f"removal.path_templates={top}/<repo>/<unit>/<short>\n")
        plan = removal_guard.RemovalList(removal_guard.Tool.DATACLASS)
        with mock.patch.dict(os.environ, {"HOME": str(home), "CONF_DIR": str(fixture)}):
            self.assertEqual(tmp_sweep.prune_dataclass_code(root, now, 14, tmp_sweep.Sweep(), plan=plan), 1)
            output = plan.publish()
            guard = removal_guard.read(build_top=top, mount_reader=lambda: (Path("/"), top),
                                       names=removal_guard.KnownNames(frozenset(), frozenset()))
            with mock.patch.object(removal_guard, "read", return_value=guard):
                self.assertEqual(removal_guard.remove_list(output, hashlib.sha256(output.read_bytes()).hexdigest()), 0)
        self.assertEqual(set(plan.rows), {Path(unread)})
        self.assertTrue(Path(unread).is_file())
        self.assertEqual(len(os.listdir(folder)), 1)


if __name__ == "__main__":
    _ = unittest.main()
