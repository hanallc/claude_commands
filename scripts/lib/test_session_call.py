"""Tell a call that a Claude session typed from a call that another program makes (List 1079)."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.lib import session_call


class TypedBySessionTests(unittest.TestCase):
    def processes(self, chain: dict[int, tuple[int, str]]) -> Path:
        """Write a /proc copy where each pid has its parent and program name."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "self").mkdir()
        for pid, (parent, program) in chain.items():
            (root / str(pid)).mkdir()
            _ = (root / str(pid) / "stat").write_text(f"{pid} ({program}) S {parent} {pid} {pid} 0 -1\n")
        return root

    def typed(self, chain: dict[int, tuple[int, str]]) -> bool:
        with patch.object(session_call, "PROC_DIR", self.processes(chain)):
            return session_call.typed_by_session(100)

    def test_a_call_with_only_shells_up_to_claude_is_typed(self) -> None:
        self.assertTrue(self.typed({100: (101, "python3"), 101: (102, "bash"), 102: (103, "zsh"), 103: (1, "claude")}))

    def test_a_call_that_another_program_makes_is_not_typed(self) -> None:
        self.assertFalse(self.typed({100: (101, "bash"), 101: (102, "python3"), 102: (103, "zsh"),
                                     103: (1, "claude")}))

    def test_a_call_with_no_claude_above_it_is_not_typed(self) -> None:
        self.assertFalse(self.typed({100: (101, "bash"), 101: (102, "zsh"), 102: (1, "systemd")}))
        self.assertFalse(self.typed({100: (101, "bash"), 101: (1, "zsh")}))

    def test_a_gone_parent_is_not_typed(self) -> None:
        self.assertFalse(self.typed({100: (101, "bash")}))

    def test_a_program_name_with_a_close_bracket_is_read_whole(self) -> None:
        with patch.object(session_call, "PROC_DIR", self.processes({101: (102, "a) S 7 (b")})):
            self.assertEqual(session_call.parent_process(101), session_call.ParentProcess(102, "a) S 7 (b"))

if __name__ == "__main__":
    _ = unittest.main()
