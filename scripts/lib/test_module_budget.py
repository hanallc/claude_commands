"""Check that each script command loads only the modules it states."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

from scripts.direct import local_release_wait
from scripts.lib import module_budget


class ModuleBudgetTests(unittest.TestCase):
    def test_a_command_that_loads_an_unstated_module_is_named(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "command.py"
            _ = script.write_text("import json\nMODULES = frozenset({'pathlib'})\nimport pathlib\n")
            loaded = module_budget.loaded_modules(script, [], os.environ)
        self.assertEqual(module_budget.extra_modules(loaded, frozenset({"pathlib"})), ["json"])

    def test_local_release_wait_loads_only_its_stated_modules(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = {**os.environ, "BUILDLOG_DIR": directory}
            loaded = module_budget.loaded_modules(Path(local_release_wait.__file__), ["0", "module-budget"], environment)
        self.assertEqual(module_budget.extra_modules(loaded, local_release_wait.MODULES), [])

    def test_process_memory_reads_resident_swapped_and_proportional_memory(self) -> None:
        memory = module_budget.process_memory(os.getpid())
        self.assertGreater(memory.rss_kb, 0)
        self.assertGreater(memory.pss_kb, 0)
        self.assertGreaterEqual(memory.swap_kb, 0)


if __name__ == "__main__":
    _ = unittest.main()
