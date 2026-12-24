"""Check that a prepared process starts a test module like a fresh module runner."""
from __future__ import annotations

import json
import os
from contextlib import ExitStack
from pathlib import Path
import sys
import tempfile
import unittest
from typing import cast

from scripts.production import gate
from scripts.test_times.prepared_modules import module_starter


class StateReport(unittest.TestCase):
    def test_report(self) -> None:
        """Print the state that the test below reads."""
        print(json.dumps({"parent": os.getppid(), "leader": os.getsid(0), "folder": tempfile.gettempdir(),
                          "buildlog": os.environ.get("BUILDLOG_DIR", ""), "modules": len(sys.modules),
                          "other": sorted(name for name, value in os.environ.items() if "/prepared" in value)}), flush=True)


@unittest.skipUnless(sys.platform == "linux", "a prepared process needs Linux")
class PreparedModuleTests(unittest.TestCase):
    def test_module_gets_private_state_and_the_gate_as_parent(self) -> None:
        repo = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as directory, ExitStack() as cleanup:
            root = Path(directory)
            folders = [root / name for name in ("prepared", "first", "second")]
            environments: list[dict[str, str]] = []
            descriptors: tuple[int, ...] = ()
            for folder in folders:
                folder.mkdir()
                environment, descriptors = gate.gate_child_environment(
                    gate.test_module_environment(folder, {**os.environ, "TMPDIR": str(root)}), ())
                environments.append(environment)
            python = str(gate.python_shim(repo))
            runner = str(gate.module_runner(repo))
            starter = cleanup.enter_context(module_starter([python, "-c", gate.SUITE_BOOTSTRAP, python, runner], repo,
                                                           environments[0], descriptors, folders[0] / "output.log"))
            for folder, environment in zip(folders[1:], environments[1:], strict=True):
                log = folder / "output.log"
                with log.open("w+") as output:
                    process = starter.start([str(Path(__file__).parent), Path(__file__).name, "StateReport.test_report"],
                                            environment, output.fileno())
                    _, status, usage = os.wait4(process.pid, 0)
                    process.returncode = os.waitstatus_to_exitcode(status)
                text = log.read_text(encoding="utf-8")
                self.assertEqual(process.returncode, 0, text)
                print(text, usage.ru_utime + usage.ru_stime, (folder / "test-times.json").read_text()[:300])
                state = cast(dict[str, object], json.loads(next(line for line in text.splitlines() if line.startswith("{"))))
                self.assertEqual(state["buildlog"], str(folder / "buildlog"))
                self.assertEqual(state["leader"], process.pid)
                self.assertEqual(state["other"], [])


if __name__ == "__main__":
    _ = unittest.main()
