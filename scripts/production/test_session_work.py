"""Check the List work that staff sessions receive."""

from collections.abc import Generator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import shlex
import unittest
from unittest.mock import patch

from scripts.production import display_cells, list_records, list_settings, owner_work, queue_order, session_work, showrunners, staff
from scripts.production import test_the_list, the_list, unit_phases, unit_queue, unit_queue_map
from scripts.direct import plan_tool
from scripts.lib import main_publish, peer_reach
from scripts.production.staff_rows_test_support import OTHER, OWNER, RUNNER

KEEPER = test_the_list.MORTY.id


def temporary_list(case: unittest.TestCase) -> Path:
    fixture = test_the_list.TheListTests()
    case.addCleanup(fixture.doCleanups)
    fixture.setUp()
    _ = os.environ.pop("SHOWRUNNER_STATE_DIR", None)
    os.environ["UNIT_QUEUE_STATE_DIR"] = str(fixture.root / "queues")
    unit_queue_map.state_root().mkdir()
    list_settings.write_model(list_records.folder(KEEPER), list_settings.Model.NEW)
    return fixture.root


def queued(owner: staff.StaffRow, title: str) -> list_records.ListItem:
    item = the_list.add(KEEPER, title, owner=owner.id, source="nate", changes={"item_type": list_records.ItemType.BUG})
    return the_list.queue_item(KEEPER, item.id, top=False, source="nate")


@contextmanager
def mac(root: Path, answer: str) -> Generator[Path]:
    """Run as the Mac. The false ssh gives this answer and keeps each command; an empty answer means that natedev is off."""
    calls, fake, saved = root / "calls", root / "ssh", root / "answer"
    _ = saved.write_text(answer)
    calls.unlink(missing_ok=True)
    _ = fake.write_text("""#!/bin/sh
for word; do :; done
printf '%s\\n' "$word" >> "$CALLS"
if [ ! -s "$ANSWER" ]; then echo "ssh: connect to host natedev port 22: timed out" >&2; exit 255; fi
if [ -n "$SLOW" ]; then exec sleep 60; fi
cat "$ANSWER"
""")
    fake.chmod(0o700)
    with patch.object(staff, "is_owner", return_value=False), patch.dict(os.environ, {
            "ZONE_SSH": str(fake), "CALLS": str(calls), "ANSWER": str(saved), "SLOW": ""}):
        yield calls


def sent(calls: Path, script: str) -> list[str]:
    words = shlex.split(calls.read_text())
    return words[words.index(f"$HOME/.claude/scripts/{script}") + 1:]


def printed(case: unittest.TestCase, arguments: list[str]) -> str:
    output = io.StringIO()
    with redirect_stdout(output):
        case.assertEqual(session_work.main(arguments), 0)
    return output.getvalue()


SILENT = "natedev does not answer (ssh: connect to host natedev port 22: timed out)"


class SessionWorkTests(unittest.TestCase):
    def test_mac_shows_the_answer_of_natedev_and_no_local_work(self) -> None:
        root = temporary_list(self)
        unit_queue_map.save(OWNER.id, ())
        item = queued(OWNER, "Repair the page")
        with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((OWNER,))):
            answer, queue = printed(self, ["text", OWNER.id]), printed(self, ["queue", OWNER.id])
        self.assertIn(item.id, answer)
        # The Mac holds an old queue and no map.
        unit_queue_map.map_path(OWNER.id).unlink()
        _ = unit_queue.state_path(OWNER.id).write_text(json.dumps([unit_queue.stored(unit_queue.QueuedItem("Old work"))]))
        with mac(root, answer) as calls:
            self.assertEqual(session_work.text(OWNER), answer.rstrip("\n"))
            self.assertEqual(sent(calls, "production/session_work.py"), ["text", OWNER.id])
        with mac(root, queue) as calls:
            self.assertEqual(session_work.queue(OWNER.id),
                             session_work.QueueWork(session_work.QueueSource.LIST, f"{item.id} take"))
            self.assertEqual(sent(calls, "production/session_work.py"), ["queue", OWNER.id])
        with mac(root, "") as calls:
            self.assertEqual(session_work.text(OWNER),
                             f"{SILENT}. Run the_list.py queue --owner {OWNER.id} when natedev answers.")
            self.assertEqual(session_work.queue(OWNER.id),
                             session_work.QueueWork(session_work.QueueSource.SILENT, error=SILENT))
            calls.unlink()
            self.assertEqual(session_work.text(replace(OWNER, kind="worker")), "")
            self.assertFalse(calls.exists())

    def test_mac_reads_skip_ssh_after_a_failed_connection(self) -> None:
        root = temporary_list(self)
        silent = session_work.QueueWork(session_work.QueueSource.SILENT, error=SILENT)
        with patch.object(peer_reach, "_record_folder", return_value=root / "reach"):
            with mac(root, "") as calls:
                self.assertEqual(session_work.queue(OWNER.id), silent)
                self.assertEqual(session_work.queue(OWNER.id), silent)
                self.assertIn(SILENT, session_work.text(OWNER))
                self.assertEqual(len(calls.read_text().splitlines()), 1)
            (root / "reach/natedev.json").unlink()
            # A slow answer after the connection has the longer limit and leaves no record.
            with (mac(root, "late") as calls, patch.dict(os.environ, {"SLOW": "yes"}),
                  patch.object(main_publish, "_natedev_limit", return_value=main_publish.CommandTimeLimit(1))):
                for _ in range(2):
                    self.assertEqual(session_work.queue(OWNER.id), session_work.QueueWork(
                        session_work.QueueSource.SILENT, error="natedev does not answer (timed out after 1 seconds)"))
                self.assertEqual(len(calls.read_text().splitlines()), 2)
            self.assertFalse((root / "reach/natedev.json").exists())

    def test_mac_units_board_and_plan_format_come_from_natedev(self) -> None:
        root = temporary_list(self)
        for run, script, arguments, words in (
                (unit_phases.command, "production/unit_phases.py", ["--production", "sdlc"],
                 ["--columns", "120", "--production", "sdlc"]),
                (plan_tool.main, "direct/plan_tool.py", ["format"], ["format"])):
            with self.subTest(script=script), patch.object(display_cells, "pane_columns", return_value=120):
                output, errors = io.StringIO(), io.StringIO()
                with redirect_stdout(output), redirect_stderr(errors):
                    with mac(root, "the answer\n") as calls:
                        self.assertEqual(run(arguments), 0)
                        self.assertEqual(sent(calls, script), words)
                    with mac(root, ""):
                        self.assertEqual(run(arguments), 1)
                self.assertEqual(output.getvalue(), "the answer\n")
                self.assertEqual(errors.getvalue(), f"{Path(script).stem}: {SILENT}\n")
        errors = io.StringIO()
        with (patch.object(display_cells, "pane_columns", return_value=None), redirect_stdout(io.StringIO()),
              redirect_stderr(errors), mac(root, "the answer\n") as calls):
            with patch.object(showrunners, "own_name", return_value="sdlc"):
                self.assertEqual(unit_phases.command([]), 0)
            self.assertEqual(sent(calls, "production/unit_phases.py"), ["--production", "sdlc"])
            with patch.object(showrunners, "own_name", side_effect=["", staff.StaffUnreachable("natedev")]):
                self.assertEqual([unit_phases.command([]), unit_phases.command([])], [1, 1])
            self.assertEqual(len(calls.read_text().splitlines()), 1)
        self.assertEqual(errors.getvalue(),
                         "unit_phases: this session is no production's showrunner; pass --production <staff name>\n"
                         + "unit_phases: natedev not reached\n")
        with patch.object(unit_phases, "main", return_value=0) as board:
            self.assertEqual(unit_phases.command(["--columns", "120", "--production", "sdlc"]), 0)
        board.assert_called_once_with(["--production", "sdlc"], 120)

    def test_staff_work_at_start_and_restart(self) -> None:
        _ = temporary_list(self)
        self.assertEqual(session_work.text(None), "")
        for row in (OWNER, RUNNER, OTHER):
            with self.subTest(role=row.kind):
                self.assertEqual(session_work.text(row), "")
                unit_queue_map.save(row.id, ())
                self.assertIn("no work", session_work.text(row))
                reminder = f"the_list.py queue --owner {row.id}"
                self.assertIn(reminder, session_work.text(row))
                held = queued(row, "Check the text")
                _ = the_list.update(KEEPER, held.id, {"marks": frozenset({list_records.ItemMark.PAUSED})}, source="nate")
                ready = queued(row, "Repair the page")
                context = session_work.text(row)
                self.assertEqual(context.splitlines()[1:-1], [
                    f"{held.id}\tCheck the text\tQueued\t1\t\tnothing\tPaused",
                    f"{ready.id}\tRepair the page\tQueued\t2\t\ttake\t"])
                self.assertIn("the_list.py take L<n>", context)
                self.assertIn("the_list.py design-take --id L<n> --run <design run>", context)
                self.assertIn("continue-design", context)
                self.assertIn(reminder, context)
                _ = owner_work.take(KEEPER, ready.id, row.id, source=row.name)
                restart = session_work.text(row)
                self.assertIn(f"{ready.id}\tRepair the page\tWorking\t\twriting\tcontinue", restart)
                self.assertEqual(session_work.text(row), restart)
        self.assertEqual(session_work.text(replace(OWNER, kind="worker")), "")
        self.assertEqual(session_work.text(replace(OWNER, paused=staff.Paused("today", "nate", "hold"))), "")
        legacy = replace(OTHER, unknown_fields={staff.LEGACY_PRODUCER_MARK: True})
        self.assertEqual(session_work.text(legacy), "")
        _ = queue_order.path(OWNER.id).write_text("{}")
        failure = session_work.text(OWNER)
        self.assertEqual(len(failure.splitlines()), 1)
        self.assertIn("queue order", failure)
        self.assertIn(f"the_list.py queue --owner {OWNER.id}", failure)
