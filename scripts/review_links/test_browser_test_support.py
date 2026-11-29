"""Tests of the shared browser helpers."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import cast
from unittest.mock import patch

from scripts.review_links import browser_test_support


class StartRefused(Exception):
    """Stop a browser start after its process call."""


class SharedBrowserEnvironmentTests(unittest.TestCase):
    def test_shared_browsers_start_without_the_environment_patch_of_a_test(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            cache = str(Path(temporary) / "cache")
            chrome_root = Path(temporary) / "chrome"
            chrome_root.mkdir()
            with (patch.dict(os.environ, {"XDG_CACHE_HOME": cache, "TEST_BROWSER_VALUE": "kept"}),
                  patch("subprocess.Popen", side_effect=StartRefused) as start,
                  patch("tempfile.mkdtemp", return_value=str(chrome_root))):
                with self.assertRaises(StartRefused):
                    _ = browser_test_support.MarionetteFirefox(Path(temporary))
                with self.assertRaises(StartRefused):
                    _ = browser_test_support.PageChrome("chrome", ())
        environments = [cast(dict[str, str], call.kwargs["env"]) for call in start.call_args_list]
        process_cache = browser_test_support.PROCESS_BROWSER_FOLDERS["XDG_CACHE_HOME"]
        self.assertNotEqual(process_cache, cache)
        self.assertEqual([(environment.get("XDG_CACHE_HOME"), environment["TEST_BROWSER_VALUE"]) for environment in environments],
                         [(process_cache, "kept")] * 2)


if __name__ == "__main__":
    _ = unittest.main()
