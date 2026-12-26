"""The number of a detached run has one form, and the scope of the command shows it."""
from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts.agents import detached_runs
from scripts.lib.run_number import NO_RUN_NUMBER, RunNumber, process_run_number, typed_run_number

NUMBER = "20261225T082204-1464073-96dd"


class RunNumberTests(unittest.TestCase):
    def test_only_the_form_of_the_start_message_is_a_number(self) -> None:
        for text in (NUMBER, f"{NUMBER}@fixture-worker"):
            self.assertEqual(typed_run_number(text), RunNumber(NUMBER))
        for text in ("", "11:22", "1464073", NUMBER.upper().replace("T", "-"), f" {NUMBER}", f"{NUMBER}0"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "is not a run number"):
                _ = typed_run_number(text)
        with self.assertRaises(ValueError):
            _ = RunNumber("11:22")

    def test_a_process_shows_the_number_of_its_command_scope(self) -> None:
        with TemporaryDirectory() as temporary:
            proc = Path(temporary)
            (proc / "7").mkdir()
            self.assertEqual(process_run_number(7, proc), NO_RUN_NUMBER)
            for kind in detached_runs.DetachedRunKind:
                scope = detached_runs._command_scope_unit(kind, f"{NUMBER}@fixture-worker")  # pyright: ignore[reportPrivateUsage]
                path = f"/user.slice/builds.slice/builds-detached.slice/{scope.slice}/{scope.unit}"
                for inside in ("", "/child"):
                    with self.subTest(kind=kind, inside=inside):
                        _ = (proc / "7/cgroup").write_text(f"1:cpu:/other\n0::{path}{inside}\n")
                        self.assertEqual(process_run_number(7, proc), RunNumber(NUMBER))
            _ = (proc / "7/cgroup").write_text("0::/user.slice/app.slice/terminal.scope\n")
            self.assertEqual(process_run_number(7, proc), NO_RUN_NUMBER)


if __name__ == "__main__":
    _ = unittest.main()
