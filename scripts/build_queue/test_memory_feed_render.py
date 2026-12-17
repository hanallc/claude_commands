"""Test memory feed render."""
from __future__ import annotations
import json
from pathlib import Path
import tempfile
from typing import cast
from scripts.lib import build_folders
from scripts.build_queue.memory_feed_test_support import BuildsPageProofFixture, setUpModule as setUpModule


def needs_all_page_proof_views(repo: Path) -> bool:
    """Use all views when the checkout lease shows nightly work."""
    try:
        lease = cast(object, json.loads(build_folders.lease_path(repo).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return False
    return isinstance(lease, dict) and cast(dict[str, object], lease).get("work") == "test-nightly"


class BuildsPageProofTests(BuildsPageProofFixture):
    def test_only_a_nightly_lease_selects_all_page_proof_views(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory) / "checkout"
            checkout.mkdir()
            lease = build_folders.lease_path(checkout)
            self.assertFalse(needs_all_page_proof_views(checkout))
            _ = lease.write_text(json.dumps({"work": "test-all"}), encoding="utf-8")
            self.assertFalse(needs_all_page_proof_views(checkout))
            _ = lease.write_text(json.dumps({"work": "test-nightly"}), encoding="utf-8")
            self.assertTrue(needs_all_page_proof_views(checkout))

    def test_builds_page_renders_the_queue_and_tooltips_in_chrome(self) -> None:
        all_views = needs_all_page_proof_views(Path(__file__).resolve().parents[2])
        directory, verdict = self.run_page_proof(gate=not all_views)
        self.assertEqual(verdict.get("views"), 6 if all_views else 1)
        self.assertEqual(list(directory.glob("*.png")), [])
        for report in ("proof.json", "steady-refresh.json"):
            self.assertFalse((directory / report).exists())
