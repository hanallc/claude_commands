#!/usr/bin/env python3
"""Test the tip after the push."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from dataclasses import replace
from datetime import datetime
import os
from pathlib import Path
import re
from typing import cast
from zoneinfo import ZoneInfo

from scripts.copies import copies

from scripts.production.checkpoint_gate import (
    PLACEMENT_FAULT, AfterMergeGateRecord, Stop, checkpoint_gate_targets, complete_gate, first_test_call, read_record, record_lock,
    main_gate_command, run_checkpoint_test_steps, save_record, send_result, test_steps,
)
from scripts.production.production_doc import ProductionDocument
from scripts.message import sessions
from scripts.production import land_queue, staff


def run_gate(path: Path) -> int:
    with record_lock(path):
        record = read_record(path)
        pid = os.getpid()
        proc_start = sessions.process_start(pid) or ""
        if record["result"] != "pending":
            print("after-merge gate already completed; no tests run", flush=True)
            return 0
        if record["pid"] != 0 and (record["pid"], record["proc_start"]) != (pid, proc_start):
            owner = sessions.process_liveness(record["pid"], record["proc_start"])
            if not isinstance(owner, sessions.SessionNotLive):
                print(f"after-merge gate held by pid {record['pid']}; no tests run", flush=True)
                return 0
        record["pid"] = pid
        record["proc_start"] = proc_start
        save_record(path, record)
    tests_started = False
    try:
        if error_text := record.get("test_error"):
            raise Stop("merge tests", "blocked", error_text, "Repair the test commands.")
        checkout = Path(record["checkout"])
        # Older receipts recorded the LOG relative to the checkout saved in the receipt.
        log = checkout / record["production_log"]
        production = ProductionDocument(Path(record["production_doc"]), record["name"], record["merge_branch"],
                                        checkout, log, ZoneInfo(record["zone"]))
        with copies.requested_source(production.checkout, copies.CommittedSource(record["tip"]), copies.NO_MERGE) as source:
            steps = test_steps(replace(production, checkout=source), tuple(record["paths"]),
                               tuple(tuple(command) for command in record["merge_tests"]))
            first = first_test_call(steps)
            # Copy preparation can only probe Verify from the checkout root.
            command = first.command if first is not None and first.folder == source else []
            # The checkpoint caller places each gate that has targets.
            if command and checkpoint_gate_targets(command, source):
                command = []
            with copies.command_tree(record["owner_id"], source, copies.CommittedSource("HEAD"),
                                     command, step="integrate") as clone:
                production = replace(production, checkout=clone)
                os.environ["BUILDLOG_UNIT"] = record["unit"]
                tests_started = True
                commands = tuple(tuple(main_gate_command(command)) for command in record["merge_tests"])
                detail = run_checkpoint_test_steps(
                    production, tuple(record["paths"]), commands,
                    frozenset(record["flakes"]), frozenset(record["flaky_tests"]), Path(record["log"]),
                )
        if complete_gate(path, record, "green", detail, lookup=land_queue.order_producer, tests_started=True):
            release_red_fix_holds(record.get("destination", record["name"]), record["checkpoint"])
        return 0
    except (Stop, copies.CopyError, OSError, ValueError, KeyError, TypeError) as error:
        detail = f"{error.step}: {error.detail}" if isinstance(error, Stop) else f"{FAILED_BEFORE_COMPLETION}{error}"
        # A gate that ended before its first test step ran no test, so it is blocked, not red (L2915).
        blocked = isinstance(error, Stop) and error.state == "blocked" or not isinstance(error, Stop) and not tests_started
        print(detail, flush=True)
        _ = complete_gate(path, record, "blocked" if blocked else "red", detail, lookup=land_queue.order_producer, tests_started=tests_started)
        return 1


def release_red_fix_holds(destination: str, checkpoint: str) -> None:
    """Free the rows held on the item of a red fix whose after-merge gate is green. A failure prints one line."""

    try:
        if item := land_queue.release_red_fix_holds(destination, checkpoint):
            print(f"after-merge gate green: rows held on {item} released", flush=True)
    except (land_queue.Refusal, OSError, ValueError) as error:
        print(f"after-merge gate green: hold release failed: {error}", flush=True)


FAILED_BEFORE_COMPLETION = "gate failed before completion: "
# A line that a test step writes to the gate log when it ends (checkpoint_gate.run_logged_step and the base split).
TEST_STEP_END = re.compile(r"_(?:BASE_)?EXIT=")


def ran_no_test(record: AfterMergeGateRecord) -> bool:
    """Whether the gate ran no test step, so it can run once more."""
    if record["result"] == "blocked":
        return PLACEMENT_FAULT in record["detail"] or record.get("tests_started") is False
    # A red record from before tests_started: only the log that the gate wrote can show that no test step ended.
    if record["result"] != "red" or "tests_started" in record or not record["detail"].startswith(FAILED_BEFORE_COMPLETION):
        return False
    try:
        text = Path(record["log"]).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return record["detail"] in text and TEST_STEP_END.search(text) is None


def retry_placement(path: Path) -> int:
    """Start a gate once more after a placement fault or a failure before its first test step. It has no test result.

    The new run starts in its own scope like the first, so the caller's run slice does not reach it.
    """
    from scripts.production import merge_checkpoint

    with record_lock(path):
        record = read_record(path)
        if not ran_no_test(record):
            print(f"after-merge gate {record['result']} with no proof that it ran no test; no run started", flush=True)
            return 2
        if record.get("placement_retry"):
            print("after-merge gate already ran once more; no run started", flush=True)
            return 2
        checkout = Path(record["checkout"])
        try:
            item = merge_checkpoint.resolved_job_item(checkout, record["checkpoint"], staff.StaffId(record["unit_id"]))
        except Stop as error:
            print(f"after-merge gate item: {error.detail}; no run started", flush=True)
            return 2
        record.update(result="pending", detail="", delivered_to=[], pid=0, proc_start="", placement_retry=True,
                      started=datetime.now(ZoneInfo(record["zone"])).isoformat())
        _ = record.pop("tests_started", None)
        failure = merge_checkpoint.launch_gate(path, record, record["tip"], checkout,
                                               {**os.environ, **copies.item_environment(item)})
    if failure:
        print(failure, flush=True)
        send_result(path, record, land_queue.order_producer)
        return 1
    print(f"after-merge gate started pid {record['pid']} on tip {record['tip']}; log {record['log']}", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--record", required=True, type=Path)
    _ = parser.add_argument("--retry-placement", action="store_true",
                            help="start a gate blocked by a placement fault once more, in a new scope")
    args = parser.parse_args()
    path = cast(Path, args.record)
    return retry_placement(path) if cast(bool, args.retry_placement) else run_gate(path)


if __name__ == "__main__":
    raise SystemExit(main())
