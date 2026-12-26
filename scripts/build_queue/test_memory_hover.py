"""Check the memory page hover with private captured readings."""
from __future__ import annotations
from scripts.build_queue import admission_records, admission_wire

from collections.abc import Mapping
from dataclasses import replace
import html
import json
import os
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from random import Random
import re
import select
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock
from unittest.mock import patch
from xml.etree import ElementTree
from typing import TypedDict, cast
from scripts.accounts import account_colors
from scripts.lint import memory_admit as gate
from scripts.build_queue import memory_feed, program_memory_feed, progress_profile as progress, queue_view, snapshot_codec
from scripts.build_queue import queue_snapshot, scheduled_runs, test_memory_feed
from scripts.build_queue.memory_files import PAGE_NAME
from scripts.lint.memory_test_support import admission_policy_fixture, write_config_fixture
from scripts.lint import test_memory_admit as memory_tests
from scripts.lib import test_hang_guard
from scripts.lib.build_steps import RECORDED_STEP_NAMES, read_step_names
from scripts.message import unit_labels
from scripts.review_links import page_frame
from scripts.review_links.browser_test_support import chrome_page_dom, firefox_probe_results, shared_chrome
from scripts.review_links import new_item_dialog
from scripts.production import staff
from scripts.review_links import staff_names
GIB = admission_records.GIB
MIB = 1024 ** 2
RAM_FIXTURE: dict[str, object] = {
    "capture_time": 100.0, "attribution_read_at": 100.0, "total_bytes": 64 * GIB, "available_bytes": 30 * GIB,
    "safety_target_bytes": 4 * GIB, "swap_target_bytes": 2 * GIB, "build_target_bytes": 6 * GIB,
    "room_bytes": 18 * GIB, "shortfall_bytes": 0, "safety_covered_bytes": 4 * GIB, "swap_covered_bytes": 2 * GIB,
    "build_covered_bytes": 6 * GIB, "safety_missing_bytes": 0, "swap_missing_bytes": 0, "build_missing_bytes": 0,
    "queued_builds_bytes": 3 * GIB, "build_tools_bytes": 2 * GIB, "cap_bytes": 31 * GIB, "rust_analyzer_bytes": GIB, "sccache_bytes": 512 * MIB,
    "other_build_tools_bytes": 512 * MIB, "ci_bytes": 2 * GIB, "agents_bytes": 8 * GIB, "desktop_bytes": 3 * GIB,
    "desktop_protection_bytes": 2 * GIB, "other_programs_bytes": 4 * GIB, "smaller_programs_bytes": GIB,
    "smaller_program_count": 5,
    "programs": [{"id": "firefox", "name": "firefox", "bytes": 2 * GIB}, {"id": "zed", "name": "zed", "bytes": GIB}],
    "kernel_bytes": 3 * GIB, "compressed_swap_bytes": GIB * 3 // 2, "kernel_structures_bytes": GIB,
    "kernel_counters_bytes": GIB // 2, "kernel_no_counter_bytes": GIB * 3 // 2, "cache_bytes": 7 * GIB, "unattributed_bytes": 2 * GIB, "missing": [], "agreement": "agree",
}
SWAP_FIXTURE: dict[str, object] = {"used_bytes": 3 * GIB, "capacity_bytes": 8 * GIB, "builds_ci_bytes": GIB,
                                   "outside_bytes": 2 * GIB, "reserve_share_percent": 50}


def header_name(cell: ElementTree.Element) -> str | None:
    """Return the name of a column header; the Machine header is an icon with the name as its label (List 1080)."""
    return cell.get("aria-label") or cell.text


def step_text(element: ElementTree.Element, path: str) -> str:
    """Return the whole text of the element at path, with the text of each element in it."""
    cell = element.find(path)
    assert cell is not None
    return "".join(cell.itertext())


# 19:06 in Asia/Ho_Chi_Minh.
PEAK_RUN_START_MS = int(datetime(2026, 11, 27, 12, 6, tzinfo=UTC).timestamp()) * 1000


def program_memory_fixture(*, started: bool, with_past: bool = True) -> program_memory_feed.ProgramMemoryView:
    compile_phase: program_memory_feed.ProgramMemoryPhase = {
        "state": "complete", "duration_ms": 8000, "segments": (((2000, GIB), (8000, 4 * GIB)),), "peak": (8000, 4 * GIB),
    }
    test_phase: program_memory_feed.ProgramMemoryPhase = {
        "state": "sampling", "duration_ms": 6000, "segments": (((2000, GIB), (6000, 2 * GIB)),), "peak": (6000, 2 * GIB),
    }
    past: program_memory_feed.ProgramMemoryRun = {
        "compile": {**compile_phase, "duration_ms": 12000, "peak": (4000, 7 * GIB),
                    "segments": (((2000, GIB), (4000, 7 * GIB)), ((10000, 4 * GIB), (12000, GIB)))},
        "test": {**test_phase, "state": "complete", "duration_ms": 10000},
        "hana_crate_bands": ((8000, 12000),), "hana_compile_ms": 4000,
    }
    not_started: program_memory_feed.ProgramMemoryPhase = {
        "state": "not_started", "duration_ms": 0, "segments": (), "peak": None,
    }
    return {
        "live": {"compile": compile_phase if started else {**compile_phase, "state": "sampling"},
                 "test": test_phase if started else not_started, "hana_crate_bands": (), "hana_compile_ms": 0},
        "past": past if with_past else None,
        "peak_run": {"kind": "saved", "started_at_ms": PEAK_RUN_START_MS} if with_past else None,
        "part_name": "Compile",
        "compile_reserve": {"bytes": 5 * GIB, "source": "live"},
        "test_reserve": ({"bytes": 3 * GIB, "source": "live"} if started else
                         {"bytes": 4 * GIB, "source": "past"} if with_past else None),
    }


PROGRAM_MEMORY_PATH = "program_memory/hana.json"


def program_memory_row() -> dict[str, object]:
    return {"key": "hana", "name": "Hana · nextest", "used": 4, "reserved": 1, "queued": True,
            "started_at": 390, "program_memory": PROGRAM_MEMORY_PATH}


def aws_cost_fixture() -> dict[str, object]:
    """Supply the same bill days to the page checks and the browser proof."""
    def money(cents: int) -> str:
        return f"{cents // 100}.{cents % 100:02}"

    prices: tuple[tuple[str, int | None, int], ...] = (
        ("estimate", 525, 193), ("estimate", 903, 359), ("billed", 253, 169),
        ("billed", 306, 214), ("billed", 471, 359), ("billed", 397, 216),
        ("billed", 835, 276), ("billed", 1319, 347), ("billed", 1029, 342),
        ("billed", 617, 145), ("billed", 1422, 325), ("billed", 770, 42),
        ("billed", 687, 0), ("final", 367, 0), ("billed", 286, 0),
        ("billed", 260, 0), ("none", None, 0), ("billed", 0, 0),
    )
    days: list[dict[str, object]] = []
    no_run_costs = {19: 127, 18: 128, 17: 37}
    for number, (state, cents, count) in zip(range(19, 1, -1), prices, strict=True):
        start = int(datetime(2026, 11, number, 9, 7, tzinfo=UTC).timestamp())
        no_run = no_run_costs.get(number, min(cents or 0, 56)) if count else cents or 0
        unrecorded_compute = 424 if number == 7 else 0
        if number == 7:
            no_run -= 103 + unrecorded_compute
        work_cost = (cents or 0) - no_run if count else 0
        work: list[tuple[str | None, int, int]] = (
            [("integrate", 84, 152), ("test all", 35, 62), ("test named", 8, 13),
             ("test affected", 58, 91), ("test nightly", 1, 2)] if number == 19 else
            [(None, count, work_cost)] if count else [])
        hana: dict[str, object] | None = {
            "runs": 7, "cost_usd": "0.78", "per_run_usd": "0.07", "idle_usd": "0.30", "idle_seconds": 8575,
        } if number == 19 else {
            "runs": 0, "cost_usd": "1.03", "per_run_usd": "0.00", "idle_usd": "1.03", "idle_seconds": None,
        } if number == 7 else None
        runs: list[dict[str, object]] = []
        hana_work: list[tuple[str | None, int, int]] = [(None, 7, 48)] if number == 19 else []
        for kind, (job, jobs, cost) in [("gate", row) for row in work] + [("hana", row) for row in hana_work]:
            offset = len(runs)
            group_start = start - offset * 20
            cents_per_run, remainder = divmod(cost, jobs)
            east = job != "test all"
            region = "us-east-1" if east else "us-west-2"
            runs.extend({"id": f"{number}-{offset + index}", "start": group_start - index * 20,
                         "job": job, "unit": "report" if job == "integrate" else None,
                         "kind": kind, "region": region, "zone": region + "a" if job else None,
                         "machine": "c7i.8xlarge" if east else "m7a.8xlarge",
                         "mode": "Spot" if east else "On-Demand",
                         "seconds": index if kind == "hana" else 574,
                         "cost_usd": money(cents_per_run + int(index < remainder))}
                        for index in range(jobs))
        if number in (17, 18):
            split_start = int(datetime(2026, 11, 18, tzinfo=UTC).timestamp())
            runs[0].update(id="midnight", start=split_start - (60 if number == 17 else 0), seconds=60)
        days.append({
            "day": f"2026-11-{number:02}", "state": state,
            "amount_usd": money(cents) if cents is not None else None,
            "runs": count,
            "jobs": [{"job": job, "runs": jobs, "cost_usd": money(cost),
                      "per_run_usd": money((cost + jobs // 2) // jobs)} for job, jobs, cost in work],
            "hana": hana, "units": [
                {"unit": "report", "runs": 84, "cost_usd": "1.52"},
                {"unit": None, "runs": 109, "cost_usd": "2.46"},
            ] if number == 19 else [{"unit": None, "runs": count, "cost_usd": money(
                work_cost if count else 103)}] if count or number == 7 else [],
            "unrecorded_compute_usd": money(unrecorded_compute), "no_run_usd": money(no_run), "runs_list": runs,
        })
    return {"zone": "America/New_York", "read_at": int(datetime(2026, 11, 18, 18, 43, tzinfo=UTC).timestamp()),
            "next_read_at": int(datetime(2026, 11, 19, 17, 43, tzinfo=UTC).timestamp()), "read_error": None,
            "price_day": "2026-11-17", "records_start": "2026-11-02", "today": "2026-11-19",
            "limits": {"day_usd": "35.00", "month_usd": "400.00"},
            "days": days, "bill_days": {
                "2026-11-17": {"state": "billed", "amount_usd": "2.53", "categories": [
                    {"name": "Machines", "detail": "machine", "amount_usd": "1.204", "parts": [
                        {"name": "c7i.8xlarge", "location": "us-east-1", "amount_usd": "1.204"}]},
                    {"name": "AWS API requests", "detail": "charge", "parts": [
                        {"name": "APIRequest", "location": "us-east-1", "amount_usd": "0.894"}]},
                    {"name": "AmazonCloudWatch", "detail": "charge", "parts": [
                        {"name": "AmazonCloudWatch-AlarmMonitorUsage", "location": "us-west-2", "amount_usd": "0.432"}]},
                ]},
                "2026-11-16": {"state": "final", "amount_usd": "3.06", "categories": [
                    {"name": "Disks", "detail": "charge", "parts": [
                        {"name": "EBS:SnapshotUsage", "location": "us-east-1", "amount_usd": "3.06"}]},
                ]},
            }, "kept": {"month_usd": "28.20", "items": [
                {"name": "Hana data disk", "month_usd": "27.20"},
                {"name": "shared storage for AWS runs", "month_usd": "1.00"}]}}


def write_page_proof_fixture(folder: Path) -> None:
    """Write every fixture file of the browser proof: readings, RAM legend, AWS costs, program memory and the framed page."""
    test_memory_feed.write_browser_fixture(folder)
    _ = (folder / "legend_ram.json").write_text(json.dumps(RAM_FIXTURE))
    _ = (folder / "aws_cost_fixture.json").write_text(json.dumps(aws_cost_fixture()))
    charts = folder / "program_memory"
    charts.mkdir(exist_ok=True)
    _ = (charts / "running-tip.json").write_text(json.dumps(program_memory_fixture(started=False)))
    page = folder / "memory_live.html"
    _ = write_config_fixture(folder / "review_links.conf")
    _ = write_config_fixture(folder / "user_zone.conf")
    with patch.dict(os.environ, {"CONF_DIR": str(folder)}):
        _ = page.write_bytes(page_frame.with_owner(page.read_bytes(), "builds", page_frame.NoShownOwner(),
                                                   staff.StaffSnapshot(()), new_item_dialog.render))


def write_running_card_fixture(folder: Path) -> None:
    fixture = test_memory_feed.MemoryFeedTests()
    try:
        fixture.setUp()
        _, remote = fixture.unitless_gpu_and_scaler_pages()
        guest = fixture.guest_gate_page()
        preparation = fixture.gpu_preparation_page()
    finally:
        fixture.doCleanups()
    _ = (folder / "running_card.json").write_text(memory_feed.page_json(remote))
    _ = (folder / "running_card_guest.json").write_text(memory_feed.page_json(guest))
    _ = (folder / "running_card_preparation.json").write_text(memory_feed.page_json(preparation))


class EvaluatorReply(TypedDict, total=False):
    output: str
    error: str


_fixture_evaluator: list[subprocess.Popen[str]] = []


def evaluate_page_script(prefix: str, script: str, payload: str) -> EvaluatorReply:
    """Run one page fixture script in the module's node evaluator.

    One node process serves every call, and each call gets a new V8 context.
    A new node process for each call cost about 0.15 s of CPU, mostly to compile the page functions.
    """
    if _fixture_evaluator and _fixture_evaluator[0].poll() is not None:
        _ = _fixture_evaluator.pop()
    if not _fixture_evaluator:
        evaluator = subprocess.Popen([test_memory_feed.node_executable(), str(Path(__file__).with_name("fixture_evaluator.cjs"))],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        unittest.addModuleCleanup(stop_fixture_evaluator, evaluator)
        _fixture_evaluator.append(evaluator)
    evaluator = _fixture_evaluator[0]
    assert evaluator.stdin is not None and evaluator.stdout is not None
    _ = evaluator.stdin.write(json.dumps({"prefix": prefix, "script": script, "input": payload}) + "\n")
    evaluator.stdin.flush()
    ready, _, _ = select.select([evaluator.stdout], [], [], test_hang_guard.TEST_HANG_GUARD_SECS)
    line: str = evaluator.stdout.readline() if ready else ""
    if not line:
        stop_fixture_evaluator(evaluator)
        stderr = evaluator.stderr.read() if evaluator.stderr is not None else ""
        return {"error": "The node evaluator gave no reply:\n" + stderr}
    return cast(EvaluatorReply, json.loads(line))


def stop_fixture_evaluator(evaluator: subprocess.Popen[str]) -> None:
    """Stop the node evaluator and wait for its exit."""
    if evaluator.poll() is None:
        evaluator.kill()
    _ = evaluator.wait()


# The user, 11-30 (List 880): a waiting row's tooltip shows no memory terms; the rest of the page shows them.
# The user, 11-30 (List 880): a waiting row keeps Needs and drops these memory lines.
# The row memory bar amounts of the first running row: its use and its reserve.
BAR_AMOUNTS = "(r => [r.used.text, r.reserve.text])(shownReading(data).stepReadings.get(data.walk[0]))"
WAIT_MEMORY_LABELS = ("Queue cap", "− Builds", "− Build reserved", "− Earlier waiters", "= Free", "= Head room",
                      "Free", "− Held elsewhere", "+ Released", "Short by")


def scheduled_marks(runs: list[scheduled_runs.RunLog], at: int, span: int) -> scheduled_runs.Marks:
    window = scheduled_runs.MarkWindow(at - span, span, bytearray((scheduled_runs.MARK_COLUMNS + 3) // 4))
    for run in runs:
        window.add(scheduled_runs.CompletedInvocation("fixture.service", run["start"], run["end"], run["status"]))
    return window.marks()


def scheduled_job(timer: str, name: str, description: str, schedule: str, next_run: int,
                  runs: list[scheduled_runs.RunLog], at: int) -> scheduled_runs.JobRow:
    return {"timer": timer, "name": name, "description": description, "schedule": schedule, "next_run": next_run,
            "day": scheduled_marks(runs, at, scheduled_runs.DAY_SECONDS),
            "week": scheduled_marks(runs, at, scheduled_runs.HISTORY_SECONDS)}


def scheduled_fixture_script(timeline: scheduled_runs.Timeline, runs: list[scheduled_runs.RunLog]) -> str:
    return """
const fixtureReport = {kind: "IndexUnavailable", reason: "No costs in this fixture", scheduled_runs: __TIMELINE__};
const fixtureLogs = __LOGS__;
const fixtureLogRequests = [];
Date.now = () => fixtureReport.scheduled_runs.read_at * 1000;
globalThis.fetch = async name => {
  const url = new URL(name, location.href);
  if (url.pathname.endsWith('/report.json')) return Response.json(fixtureReport);
  if (url.pathname === '/console/builds/scheduled-runs') {
    const before = Number(url.searchParams.get('before'));
    const limit = Number(url.searchParams.get('limit'));
    const candidates = fixtureLogs.filter(run => run.end * 1e6 <= before);
    const runs = candidates.slice(0, limit);
    fixtureLogRequests.push(runs.map(run => run.id));
    return Response.json({runs, before: candidates.length > limit ? runs.at(-1).end * 1e6 - 1 : null});
  }
  return new Response(null, {status: 404});
};
""".replace("__TIMELINE__", json.dumps(timeline)).replace("__LOGS__", json.dumps(runs))


class MemoryHoverTests(unittest.TestCase):
    def merge_step_tooltip(self, **group: object) -> list[object]:
        row = {"key": "merge-step", "kind": "mac-build", "machine": "mac", "name": "fixture: test all",
               "unit": "fixture", "repository": "hana", "used": 1.5, "started_at": 100, "read_at": 190,
               "stage": {"kind": "MacBuilding"}, "merge_group": {"id": "g-fixture", "changes": 5, "repository": "the tools in ~/.claude",
                                              "runner": "linus", "units": 2, "since": 100, "pending": 5, **group}}
        return cast(list[object], self.page_expression(
            "tooltipRows('row:merge-step', data).map(field => field.value)", {"read_at": 200, "walk": [row]}))

    def queue_move_page(self, script: str) -> bytes:
        """Return a page with the queue move functions, the reload check and the shared save functions."""
        html = Path(memory_feed.__file__).with_name("memory_live.html").read_text()
        start = html.index("const queueMovePath =")
        moves = html[start:html.index("const mergeGroupDialog =", start)]
        start = html.index("const pageVersion =")
        reload = html[start:html.index("const pageRefresh=", start)]
        return ("""<!doctype html><meta name="builds-page-version" content="v1"><body>
<div id="queue-feedback" hidden><span id="queue-status"></span></div><script>"""
                + page_frame.HELD_SEND_SCRIPT + "\n(async()=>{\n" + moves + reload + """
 const $=id=>document.getElementById(id), latest=null, failures=[];
 let refreshes=0;
 const pageRefresh={refresh:()=>refreshes++};
 const unconfirmed='The queue could not confirm the move.', line=()=>$('queue-status').textContent;
 const check=(pass,problem)=>{ if(!pass) failures.push(problem); };
 const busy=()=>Response.json({reason:'The queue is busy.'},{status:503});
 const access={token:'fixture',reply_seconds:30,repeat_seconds:0.001};
 const moveOf=digit=>({id:digit.repeat(32),rowId:'build',access,answeredAt:0});
""" + script + "\n})();\n</script>").encode()

    def test_queue_move_repeats_and_shows_the_waiting_line(self) -> None:
        probe = self.queue_move_page("""
 const realFetch=window.fetch;
 for(const later of ['','Undo not available']){
  const move=moveOf('a'), ids=[];
  let reading,finish;
  const pending=new Promise(resolve=>reading=resolve);
  queueMoves=[move];
  refreshes=0;
  window.fetch=async(path,options)=>{
   ids.push(JSON.parse(options.body).request_id);
   if(ids.length===1) return busy();
   if(ids.length===2) throw new TypeError('No reply.');
   if(ids.length===3) return new Response('');
   return new Promise(resolve=>{finish=resolve;reading();});
  };
  const sent=sendQueueMove(move,'1',{kind:'QueueMoveRequest'});
  await pending;
  check(queueMoves[0]===move && !move.answeredAt && !refreshes,'The page must keep the move while it waits.');
  check(line()===unconfirmed && !$('queue-feedback').hidden,'The page must show the waiting line.');
  queueMessage('');
  check(line()===unconfirmed,'A new action must keep the waiting line.');
  if(later) queueMessage(later,true);
  finish(Response.json({answered_at:123}));
  await sent;
  check(ids.length===4 && new Set(ids).size===1,'Each repeat must use the same request ID.');
  check(move.answeredAt===123 && refreshes===1,'The page must refresh after the move.');
  check(line()===later && $('queue-feedback').hidden===!later,'The end of the wait must remove only its own line.');
  queueMessage('');
 }
 const refused=moveOf('b');
 let requests=0;
 queueMoves=[refused];
 window.fetch=async()=>++requests===1 ? busy() : Response.json({reason:'That step left the queue.'},{status:409});
 await sendQueueMove(refused,'1',{kind:'QueueMoveRequest'});
 check(line()==='That step left the queue.' && !queueMoves.length,'A refusal must replace the waiting line.');
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
""")
        self.assertEqual(firefox_probe_results(probe), [[]])

    def test_the_page_does_not_reload_before_each_queue_move_has_its_answer(self) -> None:
        probe = self.queue_move_page("""
 const realFetch=window.fetch, consoleHidden=()=>false, paused=false;
 let reloads=0;
 const location={pathname:'/memory_live.html',reload:()=>reloads++};
 const answers=[], sent=[0,1].map(()=>Promise.withResolvers());
 window.fetch=(path,options)=>options.method==='HEAD'
  ? Promise.resolve(new Response(null,{headers:{'X-Builds-Page-Version':'v2'}}))
  : new Promise(resolve=>{answers.push(resolve);sent[answers.length-1].resolve();});
 const first=moveOf('a'), second=moveOf('b');
 queueMoves=[first,second];
 const sends=sendQueueMove(first,'1',{kind:'QueueMoveRequest'})
  .then(()=>sendQueueMove(second,'1',{kind:'QueueUndoRequest',move_request_id:first.id}));
 for(const request of sent){
  await request.promise;
  await reloadWhenPageChanges();
  check(!line() && !reloads,'The page must not reload while a move has no answer.');
  answers.at(-1)(Response.json({answered_at:123}));
 }
 await sends;
 await reloadWhenPageChanges();
 check(reloads===1,'The page must reload after the last answer.');
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
""")
        self.assertEqual(firefox_probe_results(probe), [[]])

    def test_a_new_page_does_not_send_the_waiting_move_of_a_closed_page(self) -> None:
        probe = self.queue_move_page("""
 if(location.pathname==='/old' || location.pathname==='/new'){
  const old=location.pathname==='/old', move=moveOf(old ? 'a' : 'b');
  window.fetch=async(path,options)=>{
   parent.sent(JSON.parse(options.body).request_id,line());
   return old ? busy() : Response.json({answered_at:123});
  };
  await sendQueueMove(move,'1',{kind:'QueueMoveRequest'});
  parent.finished();
  return;
 }
 const open=path=>{const frame=document.createElement('iframe');frame.src=path;document.body.append(frame);return frame;};
 const ids=[];
 let repeated,lastLine;
 const waiting=new Promise(resolve=>repeated=resolve), complete=new Promise(resolve=>window.finished=resolve);
 window.sent=(id,shown)=>{ids.push(id);lastLine=shown;if(ids.length===2) repeated();};
 const closed=open('/old');
 await waiting;
 check(ids[0]===ids[1] && lastLine===unconfirmed,'The open page must repeat its move.');
 check(localStorage.length===0,'The page must not store the move.');
 closed.remove();
 ids.length=0;
 open('/new');
 await complete;
 check(ids.join()==='b'.repeat(32),'The new page must send only its own move.');
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
""")
        self.assertEqual(firefox_probe_results(probe), [[]])

    def test_step_tooltip_shows_the_merge_group_size(self) -> None:
        fields = self.merge_step_tooltip(subset="g-fixture/s1", round=1, active=5, merged=0, sent_back=0, part="all")
        self.assertEqual(fields[:2], ["", "5 from 2 units"])
        now = "Test run 1 runs now. It tests all 5 changes together."
        self.assertIn(now, self.merge_step_tooltip(subset="g-fixture/s1", round=1, active=5, merged=0, sent_back=0,
                                                   part="all", now=now))

    def test_step_tooltip_shows_the_bisect_size_and_outcomes(self) -> None:
        fields = self.merge_step_tooltip(subset="g-fixture/s4", round=3, active=2, merged=1, sent_back=1, part="search")
        self.assertEqual(fields[1:5], ["5 from 2 units", "1", "1", "5"])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the Scheduled runs view.")
    def test_scheduled_runs_switch_windows_and_request_only_the_visible_log_batch(self) -> None:
        from scripts.build_queue.test_scheduled_runs import NIGHTLY, READ_AT, SYNC

        with tempfile.TemporaryDirectory(prefix="scheduled-runs-") as directory:
            page = Path(directory) / PAGE_NAME
            _ = page.write_text(memory_feed.page_document(0), encoding="utf-8")
            stamp = int(READ_AT.timestamp())
            runs: list[scheduled_runs.RunLog] = [
                {"id": f"{number:032x}", "start": stamp - age, "end": stamp - age + 300,
                 "status": "failed" if number < 2 else "passed", "lines": [f"fixture log {number:02d}"],
                 "assigned_unit": "builds/verify" if number == 0 else None,
                 "assigned_at": stamp - 3000 if number == 0 else None,
                 "fixed_at": stamp - 900 if number == 0 else None}
                for number, age in enumerate((3600, 7200, *range(90000, 90000 + 13 * 3600, 3600)))
            ]
            nightly_description = ("Run the full type check and test suite on the main branch. "
                                   "Send the results to the production owner when the run fails.")
            timeline: scheduled_runs.Timeline = {
                "read_at": stamp, "zone": "America/New_York",
                "jobs": [
                    scheduled_job(f"{NIGHTLY}.timer", "Nightly check", nightly_description,
                                  "03:00 EST every day on natedev", stamp + 43200, runs, stamp),
                    scheduled_job(f"{SYNC}.timer", "Claude sync", "Sync Claude on natedev.",
                                  "Every 15 minutes on natedev", stamp + 900, [], stamp),
                ],
            }
            browser = shared_chrome(self)
            session = browser.session
            _ = browser.command("Emulation.setDeviceMetricsOverride",
                                {"width": 1200, "height": 900, "deviceScaleFactor": 1, "mobile": False}, session)
            _ = browser.command("Emulation.setEmulatedMedia",
                                {"features": [{"name": "prefers-color-scheme", "value": "dark"}]}, session)
            hook = browser.command("Page.addScriptToEvaluateOnNewDocument",
                                   {"source": scheduled_fixture_script(timeline, runs)}, session)
            try:
                browser.navigate(page.as_uri())
                reply = browser.command("Runtime.evaluate", {
                    "awaitPromise": True, "returnByValue": True, "expression": r"""
(async () => {
  const check = (pass, problem) => { if (!pass) throw new Error(problem); };
  const until = (predicate, problem) => new Promise((resolve, reject) => {
    if (predicate()) { resolve(); return; }
    const observer = new MutationObserver(() => {
      if (predicate()) { observer.disconnect(); clearTimeout(timeout); resolve(); }
    });
    const timeout = setTimeout(() => { observer.disconnect(); reject(new Error(problem)); }, 5000);
    observer.observe(document.body, {childList:true, subtree:true, characterData:true, attributes:true});
  });
  await readReport("scheduled-runs-fixture");
  const section = document.querySelector("#scheduled-runs");
  check(section?.innerText.includes("Scheduled runs"), "The report shows Scheduled runs.");
  const button = label => [...section.querySelectorAll("button")].find(item => item.textContent.includes(label));
  const nightly = () => section.querySelector('[data-scheduled-timer="claude-nightly.timer"]');
  const range24 = section.querySelector('[data-scheduled-days="1"]');
  const range7 = section.querySelector('[data-scheduled-days="7"]');
  check(range24?.getAttribute("aria-pressed") === "true", "The default window is Last 24 hours.");
  check(nightly()?.innerText.includes("2 runs") && nightly().innerText.includes("2 failed"), "Count the recent runs.");
  check(button("Claude sync")?.innerText.includes("0 runs"), "Show a timer with no runs.");
  check(fixtureLogRequests.length === 0, "Do not request logs before a row click.");

  nightly().scrollIntoView({block:"center"});
  const point = nightly().getBoundingClientRect();
  nightly().dispatchEvent(new PointerEvent("pointermove", {bubbles:true, pointerType:"mouse",
    clientX:point.left + 10, clientY:point.top + 10}));
  const tip = document.querySelector("#scheduled-tip");
  check(tip?.getBoundingClientRect().width > 0, "Hover shows the timer tooltip.");
  const labels = [...tip.querySelectorAll("dt")];
  const fields = [...tip.querySelectorAll("dd")];
  check(labels.map(node => node.textContent.trim()).join("|") === "What it does|Schedule|Next run", tip.innerText);
  check(fields[0]?.textContent.includes("Run the full type check"), tip.innerText);
  check(fields[1]?.textContent.includes("03:00 EST every day on natedev"), tip.innerText);
  check(fields[2]?.textContent.includes("03:00 EST"), tip.innerText);
  const left = node => node.getBoundingClientRect().left;
  const range = document.createRange();
  range.selectNodeContents(fields[0]);
  const wrapped = [...range.getClientRects()];
  check(wrapped.length > 1, "The fixture description must wrap.");
  check(fields.every(node => Math.abs(left(node) - left(fields[0])) < 1)
    && wrapped.every(rect => Math.abs(rect.left - left(fields[0])) < 1)
    && labels.every(node => node.getBoundingClientRect().right <= left(fields[0])),
    "Wrapped text stays in a single column beside the labels.");

  range7.click();
  check(section.querySelector('[data-scheduled-days="7"]')?.getAttribute("aria-pressed") === "true", "Select Last 7 days.");
  check(nightly()?.innerText.includes("15 runs"), "The seven-day window includes 13 older runs.");
  const track = nightly().querySelector("canvas");
  const pixels = track.getContext("2d").getImageData(0, 0, track.width, track.height);
  const hasMark = (age, red) => {
    const x = Math.floor(track.width * (1 - age / (7 * 86400)));
    const index = (11 * track.width + x + 1) * 4;
    const [r, g, , alpha] = pixels.data.slice(index, index + 4);
    return alpha > 0 && (red ? r > g : g > r);
  };
  check(hasMark(3600, true) && hasMark(90000, false), "Draw red and green marks at the run times.");
  check(fixtureLogRequests.length === 0, "Changing the window must not request unselected logs.");
  nightly().click();
  const shown = index => [...section.querySelectorAll(".scheduled-run-log")]
    .some(log => log.innerText.includes("fixture log " + String(index).padStart(2, "0")));
  await until(() => shown(1), "The first two logs did not appear.");
  check(fixtureLogRequests.length === 1 && fixtureLogRequests[0].length === 2, "Request only the first two logs.");
  check(section.innerText.indexOf("fixture log 00") < section.innerText.indexOf("fixture log 01"),
    "Show the newest log first.");
  const firstLog = section.querySelector(".scheduled-run-log header").innerText;
  check(firstLog.includes("Assigned to builds/verify at Mon, Dec 7 14:10")
    && firstLog.includes("Fixed: Mon, Dec 7 14:45") && firstLog.includes("Time to fix: 40m"), firstLog);
  check(section.innerText.includes("not recorded") && section.innerText.includes("—"), section.innerText);
  check(!shown(2), "Keep older logs out of the first batch.");

  section.querySelector("#scheduled-load-more").click();
  await until(() => shown(11), "The next ten logs did not appear.");
  check(fixtureLogRequests.length === 2 && fixtureLogRequests[1].length === 10 && !shown(12), "Request ten more logs per click.");
  section.querySelector("#scheduled-load-more").click();
  await until(() => shown(14), "The last three logs did not appear.");
  check(fixtureLogRequests.length === 3 && fixtureLogRequests[2].length === 3, "Request each remaining log once.");
  check(fixtureLogRequests.flat().every((id, index) => id === fixtureLogs[index].id),
    "Request logs in newest-first order.");
  const more = section.querySelector("#scheduled-load-more");
  check(!more || more.hidden, "Hide the load control when all logs are visible.");
  return "Scheduled runs checked";
})()
""",
                }, session)
            finally:
                _ = browser.command("Page.removeScriptToEvaluateOnNewDocument", {"identifier": hook["identifier"]}, session)
        self.assertNotIn("exceptionDetails", reply, reply)
        self.assertEqual(cast(dict[str, object], reply["result"])["value"], "Scheduled runs checked")

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the Scheduled runs view.")
    def test_an_open_scheduled_row_refreshes_one_log_and_keeps_older_logs(self) -> None:
        from scripts.build_queue.test_scheduled_runs import NIGHTLY, READ_AT

        with tempfile.TemporaryDirectory(prefix="scheduled-refresh-") as directory:
            page = Path(directory) / PAGE_NAME
            _ = page.write_text(memory_feed.page_document(0), encoding="utf-8")
            stamp = int(READ_AT.timestamp())
            runs: list[scheduled_runs.RunLog] = [
                {"id": f"{number:032x}", "start": stamp - age, "end": stamp - age + 30,
                 "status": "failed", "lines": [f"fixture log {number}"],
                 "assigned_unit": None, "assigned_at": None, "fixed_at": None}
                for number, age in enumerate((3600, 7200, 10800))
            ]
            job = scheduled_job(f"{NIGHTLY}.timer", "Nightly check", "Check main.", "Daily on natedev",
                                stamp + 3600, runs, stamp)
            timeline: scheduled_runs.Timeline = {"read_at": stamp, "zone": "UTC", "jobs": [job]}
            browser = shared_chrome(self)
            session = browser.session
            hook = browser.command("Page.addScriptToEvaluateOnNewDocument",
                                   {"source": scheduled_fixture_script(timeline, runs)}, session)
            try:
                browser.navigate(page.as_uri())
                reply = browser.command("Runtime.evaluate", {"awaitPromise": True, "returnByValue": True,
                    "expression": """
(async () => {
  await readReport("initial");
  const waitForLogs = () => new Promise(resolve => {
    const observer = new MutationObserver(() => {
      if (document.querySelector("#scheduled-log-count").textContent.includes("Showing")) {
        observer.disconnect();
        resolve();
      }
    });
    observer.observe(document.querySelector("#scheduled-log-count"), {childList:true});
  });
  let displayed = waitForLogs();
  document.querySelector("[data-scheduled-timer]").click();
  await displayed;
  displayed = waitForLogs();
  document.querySelector("#scheduled-load-more").click();
  await displayed;
  const picked = fixtureLogs[0];
  picked.fixed_at = picked.end + 120;
  const refreshed = fixtureReport.scheduled_runs;
  refreshed.read_at += 300;
  displayed = waitForLogs();
  renderScheduledRuns(structuredClone(refreshed));
  await displayed;
  const newRun = {...picked, id: "f".repeat(32), start: picked.start + 60, end: picked.end + 60,
    lines: ["newest output"], fixed_at: null};
  fixtureLogs.unshift(newRun);
  refreshed.read_at += 300;
  refreshed.jobs[0].week.count = 4;
  refreshed.jobs[0].day.count = 4;
  refreshed.jobs[0].week.running = 1;
  refreshed.jobs[0].day.running = 1;
  displayed = waitForLogs();
  renderScheduledRuns(structuredClone(refreshed));
  await displayed;
  return {
    logRequests: fixtureLogRequests.map(batch => batch.length),
    shown: [...document.querySelectorAll(".scheduled-run-log pre")].map(log => log.textContent),
    fixed: document.querySelectorAll(".scheduled-run-log header")[1].textContent.includes("Time to fix: 2m"),
    row: document.querySelector(".scheduled-count").textContent,
    count: document.querySelector("#scheduled-log-count").textContent
  };
})()
"""}, session)
            finally:
                _ = browser.command("Page.removeScriptToEvaluateOnNewDocument", {"identifier": hook["identifier"]}, session)
        self.assertNotIn("exceptionDetails", reply, reply)
        self.assertEqual(cast(dict[str, object], reply["result"])["value"], {
            "logRequests": [2, 1, 1, 1], "shown": ["newest output", "fixture log 0", "fixture log 1", "fixture log 2"],
            "fixed": True, "row": "4 runs · 3 failed · Running", "count": "Running. Showing 4 of 4 runs.",
        })

    def test_decoded_work_names_match_the_table_chart_and_hover(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        page = fixture.caller_selection_page()
        expected = (
            (700001, "recorded cloud", "", "recorded cloud"),
            (50, "hana CI: nextest", "", "hana CI"),
            (301, "held caller", "", "held caller"),
            (302, "unregistered session", "", "unregistered session"),
            (304, "hana: nextest", "unregistered session", "hana: nextest"),
            (200, "recorded local", "", "recorded local"),
            (700002, "recorded cloud", "", "recorded cloud"),
            (303, "recorded slot", "", "recorded slot"),
        )
        self.assertEqual(page["reserved"], 11.0)
        self.assertEqual([row["pid"] for row in (*page["walk"], *page["waiters"])],
                         [pid for pid, *_ in expected])
        keys = [f"{kind}:{row.get('key')}" for kind, table in (("row", page["walk"]), ("wait", page["waiters"]))
                for row in table]
        self.assertEqual(len(set(keys)), len(expected))
        rendered = cast(list[str], self.page_expression(
            f"(renderWalk(data), [$('walk').innerHTML, ...{json.dumps(keys)}.map(key => tooltipHtml(key, data))])",
            cast(object, json.loads(memory_feed.page_json(page))), walk=True))
        table = ElementTree.fromstring(f"<root>{rendered[0]}</root>")
        for (pid, name, caller, title), key, hover, row in zip(expected, keys, rendered[1:],
                (*page["walk"], *page["waiters"]), strict=True):
            with self.subTest(pid=pid):
                cell = table.find(f".//tr[@data-tip='{key}']/th[@class='step']")
                chart = table.find(f".//div[@data-tip='{key}']")
                assert cell is not None and chart is not None
                ci = bool(row.get("ci_label"))
                unit = row["unit"] if row["unit"] != "—" and not ci else ""
                # A row with no unit starts with the text before ": " in its name; the rest goes in Step.
                # A CI row starts with "CI <step>", its showrunner is the small text, and Step stays empty.
                owner_name, _, step = name.partition(": ")
                self.assertEqual("".join(cell.itertext()), "" if ci else row["title"]["step"] if unit else step)
                self.assertEqual(chart.findtext(".//span[@class='name']"), f"CI {step}" if ci else unit or owner_name)
                owner = chart.find(".//span[@class='owner']")
                assert owner is not None
                self.assertEqual("".join(owner.itertext()), row.get("showrunner", "") if unit or ci else "")
                tip = ElementTree.fromstring(hover)
                self.assertEqual("".join(tip[0].itertext()), title)
                if caller:
                    self.assertEqual(next(tip[index + 1].text for index, field in enumerate(tip)
                                          if field.text == "Caller"), caller)

    def test_the_small_text_shows_only_a_showrunner_that_differs_from_the_unit(self) -> None:
        walk = [{"name": "aws-unit: test affected", "unit": "aws-unit", "showrunner": "aws", "caller": "aws-unit",
                 "queued": True},
                {"name": "builds: gate", "unit": "builds", "showrunner": "builds", "queued": True},
                {"name": "hana CI: nextest", "unit": "hana", "showrunner": "hana", "ci_label": "hana CI · hana-mac-1"},
                {"kind": "mac-build", "name": "hana: nextest", "unit": "—", "showrunner": "hana"},
                {"kind": "cloud", "name": "held caller", "caller": "held caller"}]
        lines = self.page_expression("data.walk.map(row => queueRowLabels(row).owner)", {"walk": walk})
        # A CI row always shows its showrunner as the small text.
        self.assertEqual(lines, ["aws", "", "hana", "", ""])

    def test_mac_rows_without_units_show_the_checkout_or_showrunner(self) -> None:
        runner = staff.StaffRow(staff.StaffId("builds"), "showrunner", "builds", staff.StaffRoot(),
                                current_session=staff.StaffId("builds"))
        names = staff_names.StaffNames(staff.StaffSnapshot((runner,)))
        setup = "globalThis.window=globalThis;" + staff_names.script(names.registry())[8:-9]
        mac = {"kind": "mac-build", "unit": "—", "showrunner": "—", "repository": "hana", "machine": "mac",
               "started_at": 100, "read_at": 190, "used": 1.5, "stage": {"kind": "MacBuilding"}}
        build = queue_view.MacBuild(100, "/Users/nate/clippy", 100, "cargo clippy", "hana",
                                    resident_bytes=GIB)
        matching_step = memory_feed.mac_work_row(build, queue_view.MacBuildReading(190, (build,)),
            unit_labels.UnitLabels(""), names=RECORDED_STEP_NAMES)
        ci = queue_view.mac_build_from_record({
            "pid": 101, "folder": "/Users/nate/hana", "started_at": 100,
            "command": "cargo nextest run", "repository": "hana", "origin": "ci", "gate_label": "hana-ci",
            "test_pid": 0, "resident_bytes": GIB, "counter": {}, "recorded_unit": "", "session": "",
        })
        ci_row = memory_feed.mac_work_row(ci, queue_view.MacBuildReading(190, (ci,)),
            unit_labels.UnitLabels(""), names=RECORDED_STEP_NAMES)
        labeled_rows: list[object] = []
        for gate in ("user", "unplaced"):
            labeled = replace(build, gate_label=queue_view.parse_gate_label(gate))
            row = memory_feed.mac_work_row(labeled, queue_view.MacBuildReading(190, (labeled,)),
                unit_labels.UnitLabels(""), names=RECORDED_STEP_NAMES)
            labeled_rows.append(snapshot_codec.snapshot_value(row))
        walk = [{**mac, "name": "cargo-liner: build"},
                {**mac, "name": "builds: test", "showrunner": "builds"},
                snapshot_codec.snapshot_value(matching_step),
                snapshot_codec.snapshot_value(ci_row), *labeled_rows]
        data = {"total": 64, "cap": 48, "taken": 4, "read_at": 200, "walk": walk, "waiters": []}
        rendered = cast(list[str], self.page_expression("(()=>{" + setup + "renderWalk(data);"
            + "return [$('walk').innerHTML, ...data.walk.map(row => tooltipHtml('row:'+row.key, data))];})()", data, walk=True))
        root = ElementTree.fromstring(f"<root>{rendered[0]}</root>")
        # A CI row starts with "CI <step>" and shows its showrunner as the small text.
        for index, (start, color, owner, step, gate) in enumerate((
                ("cargo-liner", None, "", "build", ""), ("builds", "role.showrunner", "", "test", ""),
                ("clippy", None, "", "clippy", ""), ("CI nextest", None, "hana", "", "hana-ci"),
                ("clippy", None, "", "clippy", "user"), ("clippy", None, "", "clippy", "unplaced"))):
            with self.subTest(start=start, gate=gate):
                chart = root.find(f".//div[@data-run='fixture-run-{index}']")
                table = root.find(f".//tr[@data-tip='row:fixture-run-{index}']")
                assert chart is not None and table is not None
                name = chart.find(".//span[@class='name']")
                assert name is not None
                self.assertEqual("".join(name.itertext()), start)
                colored = name.find("span[@data-color-text]")
                self.assertEqual(colored.get("data-color-text") if colored is not None else None, color)
                self.assertEqual(chart.findtext(".//span[@class='owner']"), owner)
                self.assertEqual(step_text(table, "th[@class='step']"), step)
                self.assertNotIn("<dt>Started by</dt>", rendered[index + 1])
                self.assertEqual("<dt>Showrunner</dt>" in rendered[index + 1], start == "builds" or bool(owner))
                if gate:
                    tip = ElementTree.fromstring(rendered[index + 1])
                    fields = dict((field.text, value.text) for field, value in zip(
                        tip.findall("dt"), tip.findall("dd"), strict=True))
                    self.assertEqual(fields.get("Mac build"), gate)

    def mac_owner_hover(self, extra: dict[str, object]) -> list[tuple[object, object]]:
        row = {"kind": "mac-build", "machine": "mac", "name": "builds: build", "unit": "—", "repository": "hana",
               "used": 1.5, "started_at": 100, "read_at": 190, "stage": {"kind": "MacBuilding"}, **extra}
        rows = cast(list[dict[str, object]], self.page_expression("tooltipRows('row:fixture-run-0', data)",
                                                                   {"read_at": 200, "walk": [row]}))
        return [(row["label"], row["value"]) for row in rows]

    def test_a_caller_that_started_a_mac_build_shows_once(self) -> None:
        rows = self.mac_owner_hover({"caller": "builds", "showrunner": "—"})
        self.assertEqual([row for row in rows if row[0] == "Started by"], [])
        self.assertEqual([row for row in rows if row[1] == "builds"], [("Caller", "builds")])

    def test_a_showrunner_that_started_a_mac_build_shows_once(self) -> None:
        rows = self.mac_owner_hover({"showrunner": "builds"})
        self.assertEqual([row for row in rows if row[0] == "Started by"], [])
        self.assertEqual([row for row in rows if row[1] == "builds"], [("Showrunner", "builds")])

    def test_the_handler_mac_tooltip_shows_the_placement_caller(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        page = cast(object, json.loads(memory_feed.page_json(fixture.handler_mac_page())))
        rows = cast(list[dict[str, object]], self.page_expression(
            "tooltipRows('row:' + data.walk.find(row => row.kind === 'mac-build').key, data)", page))
        self.assertEqual(rows[0]["label"], "handler · Phase 56c pass 2 stage CPU")
        fields = {row["label"]: row["value"] for row in rows[1:]}
        self.assertEqual(fields["Showrunner"], "cargo-liner")
        self.assertNotIn("Worker", fields)
        self.assertNotIn("Caller", fields)
        self.assertNotIn("Started by", fields)
        self.assertNotIn("unregistered session", str(rows))

    def test_handler_tooltip_keeps_the_caller_unit_when_step_text_matches(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        for showrunner in ("cargo-liner", "release.service"):
            with self.subTest(showrunner=showrunner):
                reading = fixture.handler_mac_page(caller_production=showrunner, fixed_kind="worker",
                                                   fixed_unit="infra", what="handler")
                page = cast(object, json.loads(memory_feed.page_json(reading)))
                actual = self.page_expression("""(() => {
                  const row = data.walk.find(row => row.kind === 'mac-build');
                  const [title, ...fields] = tooltipRows('row:' + row.key, data);
                  return {title: title.label, owner: fields.filter(field => ['Showrunner', 'Worker'].includes(field.label))
                    .map(field => [field.label, field.value]), queue: queueRowLabels(row)};
                })()""", page)
                self.assertEqual(actual, {"title": "handler", "owner": [["Showrunner", showrunner], ["Worker", "mirror"]],
                    "queue": {"name": "infra", "unit": "infra", "owner": "builds", "step": "handler",
                              "command": {"program": "cargo", "verb": "nextest", "options": [["", "run"], ["--jobs", "6"]],
                                          "lists": [], "packages": []}}})

    def test_handler_tooltip_shows_the_complete_structured_showrunner_name(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        reading = fixture.handler_mac_page(caller_production="release.service · builds", fixed_production="infra")
        page = cast(object, json.loads(memory_feed.page_json(reading)))
        markup = str(self.page_expression(
            "tooltipHtml('row:' + data.walk.find(row => row.kind === 'mac-build').key, data)", page, walk=True))
        tip = ElementTree.fromstring(markup)
        cells = list(tip)
        fields = {"".join(label.itertext()): "".join(value.itertext())
                  for label, value in zip(cells[:-1], cells[1:], strict=True) if label.tag == "dt"}
        self.assertEqual(fields.get("Showrunner"), "release.service · builds")
        self.assertEqual(fields.get("handler · Phase 56c pass 2 stage CPU"), "running 45s")
        self.assertNotIn("Worker", fields)

    def test_matched_mac_tooltip_keeps_the_recorded_caller(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        reading = fixture.handler_mac_page(caller_production="release$", fixed_kind="", stored_caller="")
        rows = self.read_work_tooltip(reading, "mac-build")
        fields = {row["label"]: row["value"] for row in rows[1:]}
        self.assertEqual((fields.get("Caller"), fields.get("Worker"), fields.get("Showrunner")),
                         ("impl2", "impl2", "release$"))

    def test_matched_mac_tooltip_keeps_the_base_caller_when_the_placement_worker_differs(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        reading = fixture.handler_mac_page(fixed_kind="worker", fixed_production="release$",
                                           stored_caller="recorded caller")
        row, = (row for row in reading["walk"] if row.get("kind") == "mac-build")
        self.assertEqual(row.get("caller"), "mirror")
        rows = self.read_work_tooltip(reading, "mac-build")
        fields = {row["label"]: row["value"] for row in rows[1:]}
        self.assertEqual((fields.get("Caller"), fields.get("Worker"), fields.get("Showrunner")),
                         ("mirror", "mirror", "cargo-liner"))

    def test_mac_tooltip_omits_a_filtered_showrunner_when_unit_spacing_differs(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        reading = fixture.handler_mac_page(recorded_unit="core  services", caller_unit="core services",
                                           fixed_kind="worker", fixed_unit="core  services",
                                           fixed_production="release.service")
        rows = self.read_work_tooltip(reading, "mac-build")
        fields = {row["label"]: row["value"] for row in rows[1:]}
        self.assertEqual(rows[0]["label"], "core services · Phase 56c pass 2 stage CPU")
        self.assertNotIn("Showrunner", fields)
        self.assertEqual(fields.get("Worker"), "mirror")

    def test_mac_tooltip_preserves_the_base_owner_for_distinct_units_with_similar_names(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        for recorded_unit, caller_unit in (("core  services", "core services"), ("core services", "core  services")):
            with self.subTest(recorded_unit=recorded_unit, caller_unit=caller_unit):
                reading = fixture.handler_mac_page(recorded_unit=recorded_unit, caller_unit=caller_unit,
                                                   fixed_kind="worker", fixed_unit=recorded_unit)
                row, = (row for row in reading["walk"] if row.get("kind") == "mac-build")
                self.assertNotIn("tooltip_owner_override", row)
                rows = self.read_work_tooltip(reading, "mac-build")
                fields = {row["label"]: row["value"] for row in rows[1:]}
                self.assertEqual(rows[0]["label"], "core services · Phase 56c pass 2 stage CPU")
                self.assertEqual((fields.get("Showrunner"), fields.get("Worker")), ("builds", "mirror"))

    def test_mac_tooltip_matches_the_same_raw_two_space_unit_name(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        reading = fixture.handler_mac_page(recorded_unit="core  services", caller_unit="core  services")
        rows = self.read_work_tooltip(reading, "mac-build")
        fields = {row["label"]: row["value"] for row in rows[1:]}
        self.assertEqual(rows[0]["label"], "core  services · Phase 56c pass 2 stage CPU")
        self.assertEqual(fields.get("Showrunner"), "cargo-liner")

    def test_mac_tooltip_uses_the_base_owner_when_the_matched_caller_has_no_showrunner(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        recorded_labels = unit_labels.recorded_member_labels

        def labels_without_showrunner(snapshot: staff.StaffSnapshot, member: staff.StaffRow) -> unit_labels.UnitLabels:
            labels = recorded_labels(snapshot, member)
            return replace(labels, showrunner="") if member.name == "impl2" else labels

        missing_marker = fixture.handler_mac_page(caller_production="—", fixed_production="infra")
        with mock.patch.object(unit_labels, "recorded_member_labels", side_effect=labels_without_showrunner):
            empty_label = fixture.handler_mac_page(fixed_production="infra")
        for showrunner, reading in (("—", missing_marker), ("", empty_label)):
            with self.subTest(showrunner=showrunner):
                row, = (row for row in reading["walk"] if row.get("kind") == "mac-build")
                self.assertNotIn("tooltip_owner_override", row)
                rows = self.read_work_tooltip(reading, "mac-build")
                self.assertEqual(rows[0]["label"], "infra: Phase 56c pass 2 stage CPU")
                self.assertEqual([field["value"] for field in rows if field["label"] == "Showrunner"], ["infra"])

    def test_guest_tooltip_keeps_the_showrunner_after_a_unit_rename(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        owner = unit_labels.make_labels("impl2", unit_labels.UnderShowrunner("builds", "", ""),
                                       unit_labels.UnitWithoutRunningDirector("handler-v2"))
        reading = fixture.guest_gate_page(unit="handler", owner=owner)
        row = next(row for row in reading["walk"] if row["pid"] == 8200)
        self.assertEqual((row["unit"], row.get("showrunner")), ("handler", "builds"))
        page = cast(dict[str, object], json.loads(memory_feed.page_json(reading)))
        tips, _ = fixture.render_assignment_table(page)
        texts = "\n".join(tips["walk"][reading["walk"].index(row)]).splitlines()
        self.assertIn("Showrunner  builds", texts)
        self.assertNotIn("Showrunner  unknown", texts)

    def test_unitless_tooltips_keep_the_base_memory_format_in_owner_names(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        mac = fixture.handler_mac_page(recorded_unit="other", fixed_production="release 1024 MiB")
        aws = fixture.cloud_owner_page("nextest",
            identity=admission_wire.Identity("", "release 1024 MiB", "nextest", ""))
        for kind, reading in (("mac-build", mac), ("cloud", aws)):
            with self.subTest(kind=kind):
                row = next(row for row in reading["walk"] if row.get("kind") == kind)
                self.assertEqual(row.get("showrunner"), "release 1024 MiB")
                self.assertIn(row["unit"], ("", "—"))
                rows = self.read_work_tooltip(reading, kind)
                self.assertEqual([field["value"] for field in rows if field["label"] == "Showrunner"],
                                 ["release 1024 MiB"])

    def read_work_tooltip(self, reading: memory_feed.MemoryPage, kind: str) -> list[dict[str, object]]:
        page = cast(object, json.loads(memory_feed.page_json(reading)))
        return cast(list[dict[str, object]], self.page_expression(
            f"tooltipRows('row:' + data.walk.find(row => row.kind === {json.dumps(kind)}).key, data)", page))

    def test_tooltips_omit_a_filtered_showrunner(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        owner = unit_labels.make_labels("director", unit_labels.UnderShowrunner("release.service", "", ""),
                                       unit_labels.DirectsUnit("research"))
        reading = fixture.owner_machine_page(owner)
        page = cast(object, json.loads(memory_feed.page_json(reading)))
        actual = self.page_expression("""Object.fromEntries([['row', data.walk], ['wait', data.waiters]].flatMap(
          ([key, rows]) => rows.map(row => [key + ':' + (row.kind || 'local'), [row.title.unit, row.showrunner,
            tooltipRows(key + ':' + row.key, data).filter(field => field.label === 'Showrunner').map(field => field.value)]])))""",
            page)
        self.assertEqual(actual, {key: ["research", "release.service", []] for key in
                                  ("row:local", "row:mac-build", "row:cloud", "wait:local", "wait:cloud")})

    def test_older_mac_row_keeps_its_title_and_omits_a_filtered_showrunner(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        owner = unit_labels.make_labels("director", unit_labels.UnderShowrunner("release.service", "", ""),
                                       unit_labels.DirectsUnit("handler"))
        reading = fixture.owner_machine_page(owner)
        page = cast(object, json.loads(memory_feed.page_json(reading)))
        rows = cast(list[dict[str, object]], self.page_expression("""(() => {
          const row = data.walk.find(row => row.kind === 'mac-build');
          delete row.tooltip_unit;
          delete row.unit;
          return tooltipRows('row:' + row.key, data);
        })()""", page))
        self.assertEqual(rows[0]["label"], "handler · nextest")
        self.assertNotIn("Showrunner", [field["label"] for field in rows])

    def test_running_machine_shows_the_feed_value(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        native = next(row for row in fixture.handler_mac_page()["walk"] if row.get("kind") == "mac-build")
        guest = next(row for row in fixture.guest_gate_page()["walk"] if row.get("guest_run"))
        reading = {"total": 64, "read_at": 200, "walk": [
            {"name": "gpu", "kind": "cloud", "machine": "hana-gpu", "machine_name": "g6.2xlarge"},
            {"name": "cpu", "kind": "cloud", "machine": "hana-gpu", "machine_name": "—"},
            {"name": "fixture", "kind": "cloud", "machine": "aws", "machine_name": "Feed value"},
            snapshot_codec.snapshot_value(native), snapshot_codec.snapshot_value(guest)]}
        rendered = self.page_expression("(renderWalk(data), $('walk').innerHTML)", reading, walk=True)
        table = ElementTree.fromstring(f"<root>{rendered}</root>")
        cells = table.findall(".//td[@class='machine-label']/span")
        self.assertEqual([cell.text for cell in cells], ["g6.2xlarge", "—", "Feed value", "mac", "mac-linux"])

    def test_running_regions_show_the_reported_region_or_configured_place(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        registry = fixture.root / "build_targets.conf"
        _ = write_config_fixture(registry, "place.natedev=Richmond\nplace.mac=Portland\n")
        published = test_memory_feed.fixture_published_view(test_memory_feed.reservation_reading())
        with (mock.patch.object(memory_feed, "host_name", return_value="natedev"),
              mock.patch.object(queue_snapshot, "read_view_snapshot", return_value=published)):
            local = next(row for row in memory_feed.reading()["walk"] if row.get("machine") == "natedev")
            _ = registry.write_text(registry.read_text().replace("place.natedev=Richmond\n", ""))
            unconfigured = next(row for row in memory_feed.reading()["walk"] if row.get("machine") == "natedev")
        native = next(row for row in fixture.handler_mac_page()["walk"] if row.get("kind") == "mac-build")
        guest = next(row for row in fixture.guest_gate_page()["walk"] if row.get("guest_run"))
        aws_page, _with_job = fixture.unitless_gpu_and_scaler_pages()
        scaler = next(row for row in aws_page["walk"] if row.get("machine") == "claude-aws")
        gpu = next(row for row in aws_page["walk"] if row.get("machine") == "hana-gpu")
        reading = {"total": 64, "read_at": 200, "walk": snapshot_codec.snapshot_value(
            [scaler, gpu, local, native, guest, {**unconfigured, "key": "unconfigured-local"}])}
        rendered = self.page_expression("(renderWalk(data), $('walk').innerHTML)", reading, walk=True)
        table = ElementTree.fromstring(f"<root>{rendered}</root>")
        cells = table.findall(".//td[@class='machine-region']")
        self.assertEqual(["".join(cell.itertext()) for cell in cells],
                         ["eu-south-2", "—", "Richmond", "Portland", "Portland", "—"])

    def test_older_same_name_rows_omit_a_filtered_showrunner(self) -> None:
        cases: tuple[tuple[str, dict[str, object]], ...] = (
            ("native Mac", {"kind": "mac-build", "machine": "mac"}),
            ("Mac Linux guest", {"machine": "mac-linux", "guest_run": {"target": "mac-linux", "attempt": "fixture"},
                                 "used": {"kind": "RunUseUnavailable", "reason": "remote memory is unavailable"}}),
            ("local", {"machine": "natedev", "queued": True}),
            ("AWS", {"kind": "cloud", "machine": "aws"}),
            ("ended-step hold", {"machine": "natedev", "queued": True, "between_steps": True, "reserved": 1}),
        )
        for kind, fields in cases:
            with self.subTest(kind=kind):
                row = {"name": "handler", "unit": "handler", "title": {"unit": "", "step": "handler"},
                       "showrunner": "release.service", "started_at": 100, "used": 1, "reserved": 0, **fields}
                rows = cast(list[dict[str, object]], self.page_expression(
                    "tooltipRows('row:fixture-run-0', data)", {"walk": [row], "read_at": 200}))
                self.assertEqual(rows[0]["label"], "handler")
                self.assertNotIn("Showrunner", [field["label"] for field in rows])

    def test_unreadable_aws_gate_tooltip_omits_a_filtered_showrunner(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        owner = unit_labels.make_labels("director", unit_labels.UnderShowrunner("release.service", "", ""),
                                       unit_labels.DirectsUnit("research"))
        reading = fixture.gate_job_page("gate", (), owner=owner)
        row, = (row for row in reading["walk"] if row.get("kind") == "cloud")
        self.assertEqual((row["title"], row["unit"], row.get("showrunner")),
                         ({"unit": "", "step": "research"}, "research", "release.service"))
        self.assert_no_showrunner_in_tooltip(reading, row, "research")

    def test_same_name_local_and_native_mac_steps_keep_the_tooltip_unit(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        owner = unit_labels.make_labels("director", unit_labels.UnderShowrunner("release.service", "", ""),
                                       unit_labels.DirectsUnit("nextest"))
        reading = fixture.owner_machine_page(owner, local_what="nextest")
        local, = (row for row in reading["walk"] if row.get("queued"))
        mac, = (row for row in reading["walk"] if row.get("kind") == "mac-build")
        for row in (local, mac):
            with self.subTest(kind=row.get("kind", "local")):
                self.assertEqual(row["title"], {"unit": "", "step": "nextest"})
                self.assertEqual(row["unit"], "nextest")
                self.assert_no_showrunner_in_tooltip(reading, row, "nextest")

    def test_same_name_ended_step_keeps_the_tooltip_unit(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        reading = fixture.ended_step_hold_page("test hana")
        row, = reading["walk"]
        self.assertEqual(row["title"], {"unit": "", "step": "test hana"})
        self.assert_no_showrunner_in_tooltip(reading, row, "test hana")

    def assert_no_showrunner_in_tooltip(self, reading: memory_feed.MemoryPage,
                                       row: memory_feed.RowQueueNotes, title: str) -> None:
        page = cast(object, json.loads(memory_feed.page_json(reading)))
        key = row.get("key", "")
        rows = cast(list[dict[str, object]], self.page_expression(
            f"tooltipRows({json.dumps('row:' + key)}, data)", page))
        self.assertEqual(rows[0]["label"], title)
        self.assertNotIn("Showrunner", [field["label"] for field in rows[1:]])

    def test_queue_rows_show_unit_showrunner_step_and_one_running_target(self) -> None:
        # nate, 2026-11-21 and 2026-11-23: the unit starts the row, the showrunner is the small text under it,
        # Step comes after Verify, no Unit or Slot column, and a running row's Machine cell is one icon.
        unit = staff.StaffRow(staff.StaffId("builder"), "unit", "builder", staff.StaffRoot(), current_session=staff.StaffId("builder"))
        runner = staff.StaffRow(staff.StaffId("builds"), "showrunner", "builds", staff.StaffRoot(),
                                current_session=staff.StaffId("builds"))
        names = staff_names.StaffNames(staff.StaffSnapshot((unit, runner)))
        setup = "globalThis.window=globalThis;" + staff_names.script(names.registry())[8:-9]
        row = {"name": "builder: nextest hana", "unit": "builder", "showrunner": "builds", "caller": "impl3",
               "queued": True, "started_at": 100, "used": 1, "reserved": 0, "counted": 1, "machine": "natedev",
               "title": {"unit": "builder", "step": "nextest hana"}, "detail": "building tests",
               "verify": {"verb": "test", "call": "verify test hana", "step": "nextest", "total": 1, "position": 1}}
        ci = {"name": "hana CI", "unit": "", "showrunner": "builds", "queued": True,
              "ci_label": "hana CI · runner", "detail": "doctests",
              "started_at": 100, "used": 1, "reserved": 0, "counted": 1}
        guest = {"name": "builder: gate", "unit": "builder", "showrunner": "builds", "queued": True,
                 "started_at": 100, "used": 1, "reserved": 0, "counted": 1, "machine": "mac-linux",
                 "guest_run": {"target": "mac-linux", "attempt": "guest-attempt"},
                 "targets": ["natedev", "mac-linux", "hana-gpu"], "runs_on": "natedev or mac-linux or hana-gpu",
                 "title": {"unit": "builder", "step": "gate"}}
        native = {**guest, "name": "builder: mac gate", "machine": "mac", "guest_run": None,
                  "targets": ["mac", "natedev", "mac-linux", "hana-gpu"], "runs_on": "mac or natedev or mac-linux or hana-gpu"}
        waiting = {"name": "builder: gate", "unit": "builder", "showrunner": "builds", "caller": "test",
                   "since": 100, "need": 1, "title": {"unit": "builder", "step": "test affected"},
                   "targets": ["natedev", "mac-linux", "hana-gpu"]}
        data = {"total": 64, "cap": 48, "taken": 4, "read_at": 200, "walk": [row, ci, guest, native], "waiters": [waiting]}
        rendered = cast(list[str], self.page_expression("(()=>{" + setup + "renderWalk(data);"
            + "return [$('walk').innerHTML, ...data.walk.map(row => tooltipHtml('row:'+row.key, data))];})()", data, walk=True))
        root = ElementTree.fromstring(f"<root>{rendered[0]}</root>")
        for selector, labels in (
            (".//thead/tr/th", ["Stage", "Done", "Dur", "Step", "Machine", "Region", "Machine", "Cost", "vCPU", "CPU"]),
            (".//tr[@class='queue-head']/th", ["#", "Done", "Waiting", "Step", "Machine"]),
        ):
            headers = root.findall(selector)
            self.assertEqual([header_name(cell) for cell in headers[:-2]], labels)
            machine = next(cell for cell in headers if cell.get("class") == "machine")
            self.assertEqual((machine.get("title"), machine.text, [child.tag for child in machine]), ("Machine", None, ["svg"]))
            self.assertEqual([(cell.get("class"), cell.text) for cell in headers[-2:]], [("row-action", None), ("kill", None)])
        # List 1076: the PID has no column.
        self.assertEqual(root.findall(".//*[@class='pid']"), [])
        self.assertEqual(root.findall(".//*[@class='unit']") + root.findall(".//*[@class='slot']"), [])
        for key, step in (("row:fixture-run-0", "nextest hana"), ("row:fixture-run-2", "gate"),
                          ("wait:fixture-wait-0", "test affected")):
            with self.subTest(key=key):
                chart = root.find(f".//div[@data-tip='{key}']")
                table = root.find(f".//tr[@data-tip='{key}']")
                assert chart is not None and table is not None
                self.assertEqual(chart.findtext(".//span[@class='name']/span[@data-color-text='role.unit-director']"), "builder")
                self.assertEqual(chart.findtext(".//span[@class='owner']/span[@data-color-text='role.showrunner']"), "builds")
                self.assertIsNone(table.find("td[@class='verify']"))
                self.assertEqual(step_text(table, "th[@class='step']"), step)
        for key, machine in (("row:fixture-run-0", "natedev"), ("row:fixture-run-2", "mac-linux"),
                             ("row:fixture-run-3", "mac")):
            with self.subTest(key=key):
                cell = root.find(f".//tr[@data-tip='{key}']/td[@class='machine']")
                assert cell is not None
                self.assertEqual([(icon.get("class"), icon.get("aria-label"), icon.get("data-machine")) for icon in cell],
                                 [("machine machine-icon run", machine, machine)])
        waiting_target = root.find(".//tr[@data-tip='wait:fixture-wait-0']/td[@class='machine']")
        assert waiting_target is not None
        self.assertEqual([(icon.get("class"), icon.get("aria-label"), icon.get("data-machine")) for icon in waiting_target],
                         [("machine machine-icon dim", name, name) for name in ("natedev", "mac-linux", "hana-gpu")])
        # The user, 11-30 (List 875): Targets show the Machine column icons, with no "or" words.
        # nate, 12-16 (L2918): Runs on shows the same icons, never machine names in words.
        def target_icons(html: str, label: str = "Targets") -> list[str]:
            found = re.search(rf'<dt class="target-icons">{label}</dt><dd class="target-icons">(.*?)</dd>', html)
            assert found is not None
            self.assertNotIn(" or ", found.group(1))
            return re.findall(r'<span class="machine machine-icon" data-machine="[^"]+"[^>]*role="img" aria-label="([^"]+)">',
                              found.group(1))

        self.assertEqual(target_icons(rendered[3], "Runs on"), ["mac-linux"])
        self.assertEqual(target_icons(rendered[3]), ["natedev", "mac-linux", "hana-gpu"])
        self.assertEqual(target_icons(rendered[4]), ["mac", "natedev", "mac-linux", "hana-gpu"])
        self.assertNotIn("Named targets", rendered[3] + rendered[4])
        self.assertEqual(root.findtext(".//div[@data-run='fixture-run-1']//span[@class='name']"), "hana CI")
        self.assertEqual(root.findtext(".//div[@data-run='fixture-run-1']//span[@class='owner']"), "")
        self.assertEqual(step_text(root, ".//tr[@data-tip='row:fixture-run-1']/th[@class='step']"), "")
        self.assertNotIn("impl3", rendered[0])
        self.assertNotIn("building tests", rendered[0])
        self.assertIn("<dt>Caller</dt><dd>impl3</dd>", rendered[1])
        self.assertIn("<dt>Detail</dt><dd>building tests</dd>", rendered[1])
        self.assertIn("<dt>Detail</dt><dd>doctests</dd>", rendered[2])

    def test_each_machine_has_its_icon_in_both_states(self) -> None:
        forms = {
            "natedev": ("#machine-linux", None, None),
            "mac": ("#machine-apple", None, None),
            # nate, 12-01 (List 1038): a big Apple with a small Linux badge.
            "mac-linux": ("#machine-apple", "#machine-linux", None),
            "aws": ("#machine-cloud", None, None),
            "claude-aws": ("#machine-cloud", "#machine-linux", None),
            "hana-gpu": ("#machine-cloud", None, "⚡"),
        }
        self.assertEqual(len(set(forms.values())), len(forms))
        rendered = self.page_expression(
            'data.states.flatMap(state => data.names.map(name => machineIcon(name, state))).join("")',
            {"states": ["run", "dim", "off"], "names": list(forms)}, walk=True)
        icons = ElementTree.fromstring(f"<root>{rendered}</root>")
        self.assertEqual(len(icons), 3 * len(forms))
        for index, state in enumerate(("run", "dim", "off")):
            for offset, (name, (symbol, badge_symbol, emoji_badge)) in enumerate(forms.items()):
                with self.subTest(name=name, state=state):
                    icon = icons[index * len(forms) + offset]
                    self.assertEqual(icon.get("class"), f"machine machine-icon {state}")
                    self.assertEqual(icon.get("data-machine"), name)
                    self.assertEqual(icon.get("aria-label"), f"{name} (not available)" if state == "off" else name)
                    self.assertEqual(icon.get("role"), "img")
                    self.assertEqual(icon.get("data-badge"), emoji_badge)
                    expected: list[tuple[str | None, list[str | None]]] = [(None, [symbol])]
                    # The badge comes last, so it stays on top of the off mark.
                    if state == "off":
                        expected.append(("machine-off", []))
                    if badge_symbol is not None:
                        expected.append(("machine-badge", [badge_symbol]))
                    self.assertEqual([(svg.get("class"), [use.get("href") for use in svg.findall("use")])
                                      for svg in icon], expected)
                    self.assertTrue(all(svg.tag == "svg" and svg.get("aria-hidden") == "true" for svg in icon))

    def role_setup(self, members: tuple[staff.StaffRow, ...] | None = None) -> str:
        if members is None:
            members = tuple(staff.StaffRow(staff.StaffId(name), "unit", name, staff.StaffRoot(),
                            current_session=staff.StaffId(name)) for name in ("builder", "helper", "queue", "report"))
        colors = {"role.unit-director": "#ffaf02", "role.showrunner": "#a379fd", "role.worker": "#ff0404"}
        with patch.object(account_colors, "role_colors", return_value=colors):
            names = staff_names.StaffNames(staff.StaffSnapshot(members))
        return "globalThis.window=globalThis;" + staff_names.script(names.registry(), names.role_labels())[8:-9]

    def test_role_labels_color_tooltips_targets_and_aws_controls(self) -> None:
        tip, held, targets, grouped, individual, csv = cast(list[str], self.page_expression(
            "(()=>{" + self.role_setup() + """
            renderTargets([{target:"Mac", state:"Held", unit:"builder", showrunner:"builds"}]);
            return [tipRowsHtml(ownerFields({showrunner:"builds", runner:"worker", worker:"worker"})),
              tipRowsHtml(tooltipRows("held:4242-99", data)), $('targets').innerHTML,
              awsDayDetail(data.days[0], data.price_day, {groupBy:"unit", openGroups:new Set()}),
              awsDayDetail(data.days[0], data.price_day, {groupBy:"none", openGroups:new Set()}),
              awsRunsCsv(data.days)];
            })()""", {**aws_cost_fixture(), "held_places": [self.kept_place_row()]}, walk=True))
        self.assertRegex(tip, r'<dt><span[^>]*data-color-text="role.showrunner" style="color:#a379fd">Showrunner</span></dt>')
        self.assertRegex(tip, r'<dt><span[^>]*data-color-text="role.worker" style="color:#ff0404">Worker</span></dt>')
        self.assertRegex(held, r'<dt[^>]*><span[^>]*data-color-text="role.unit-director" style="color:#ffaf02">Unit</span></dt>')
        self.assertEqual(held.count('style="color:#ffaf02">queue</span>'), 3)
        self.assertRegex(targets, r'data-color-text="role.unit-director"[^>]*>Unit</span> ')
        self.assertRegex(targets, r'data-color-text="role.showrunner"[^>]*>Showrunner</span> builds')
        for table in (grouped, individual):
            self.assertRegex(table, r'<th scope="col"><span[^>]*data-color-text="role.unit-director"'
                             + ' style="color:#ffaf02">Unit</span></th>')
        self.assertIn('data-aws-group-by="unit" aria-pressed="false" style="--role-label-color:#ffaf02">Unit</button>',
                      individual)
        self.assertRegex(individual, r'<td><span[^>]*data-color-text="role.unit-director" style="color:#ffaf02">report</span></td>')
        self.assertIn('<td>Unit not recorded</td>', individual)
        self.assertIn('"Unit"', csv.splitlines()[0])
        self.assertNotIn('data-color-text', csv)

    def test_target_fallback_keeps_holder_text_and_colors_only_staff_names(self) -> None:
        for holder in ("nate", "builder", "<unknown>"):
            for role_label in ("", "—"):
                with self.subTest(holder=holder, role_label=role_label):
                    rows = [{"target": "Mac", "state": "Held", "until": "", "since": "",
                             "holder": holder, "unit": role_label, "showrunner": role_label}]
                    body = str(self.page_expression("(()=>{" + self.role_setup()
                        + "renderTargets(data.targets);return $('targets').innerHTML;})()", {"targets": rows}, walk=True))
                    owner = ElementTree.fromstring("<root>" + body + "</root>").find(".//div[@class='target-owner']")
                    assert owner is not None
                    self.assertEqual("".join(owner.itertext()), "Holder " + holder)
                    self.assertEqual(len(owner.findall("span")), int(holder == "builder"))

    def test_move_notices_use_the_unit_color_and_escape_the_detail(self) -> None:
        data = {"total": 64, "cap": 48, "taken": 4, "read_at": 200, "move_notices": [
            {"unit": "builder", "detail": "Move saved at 16:30 PST, waiting for the queue"},
            {"unit": "", "detail": "Not applied: <reason>"},
        ]}
        body, shown, hidden = cast(tuple[str, bool, bool], self.page_expression("(() => {" + self.role_setup()
            + "renderWalk(data);const notices = $('move-notices');"
            + "const body = notices.innerHTML, shown = !notices.hidden;"
            + "renderWalk({...data, move_notices: []});return [body, shown, notices.hidden];})()", data, walk=True))
        self.assertTrue(shown)
        self.assertTrue(hidden)
        notices = ElementTree.fromstring(f"<root>{body}</root>")
        self.assertEqual([notice.tag for notice in notices], ["div", "div"])
        self.assertEqual("".join(notices[0].itertext()), "builder: Move saved at 16:30 PST, waiting for the queue")
        self.assertEqual(notices[0][0].get("data-color-text"), "role.unit-director")
        self.assertEqual("".join(notices[1].itertext()), "Not applied: <reason>")

    def test_the_tables_have_no_moved_column_even_for_a_row_with_a_saved_move(self) -> None:
        # nate, 11-30 (List 919): the Moved column is removed; a saved move shows nothing.
        move = {"kind": "bump", "who": "nate <test>", "from_place": 31, "to_place": 1, "at": "12:22 PST"}
        data = {"total": 64, "cap": 48, "taken": 4, "read_at": 200,
                "walk": [{"name": "phases", "queued": True, "last_move": move}],
                "waiters": [{"name": "report", "since": 100, "need": 1, "place": 2, "last_move": move},
                            {"name": "fps", "since": 100, "need": 1, "place": 3}],
                "held_places": [{"kind": "held", "position": 4, "unit": "queue", "verify": "", "step": "",
                                 "kept_until": "22:37 PST"}]}
        rendered = str(self.page_expression("(renderWalk(data), $('walk').innerHTML)", data, walk=True))
        table = ElementTree.fromstring(f"<root>{rendered}</root>").find(".//table")
        assert table is not None
        self.assertTrue(all([cell.get("class") for cell in row[-2:]] == ["row-action", "kill"] for row in table.findall(".//tr")))
        self.assertEqual(table.findall(".//*[@class='moved']"), [])
        self.assertNotIn("Moved", [cell.text for cell in table.iter("th")])
        self.assertNotIn("move-mark", rendered)
        self.assertNotIn("moved:", rendered)
        self.assertNotIn("nate <test>", "".join(table.itertext()))
        page = Path(memory_feed.__file__).with_name("memory_live.html").read_text()
        for removed in ("bump-key", "someone moved the run to the top of the line", "bumpMark", "kind === 'moved'"):
            self.assertNotIn(removed, page)

    def test_tooltip_colors_only_fields_that_name_staff(self) -> None:
        data = {"waiters": [{"name": "Compile", "unit": "builder", "showrunner": "helper",
                "runner": "worker", "worker": "builder", "kind": "build-step",
                "title": {"unit": "builder", "step": "Compile"}, "because": "builder", "runs_on": "builder", "why": "builder"}]}
        body = str(self.page_expression("(()=>{" + self.role_setup()
            + "return tooltipHtml('wait:fixture-wait-0',data);})()", data, walk=True))
        grid = ElementTree.fromstring(body)
        because = next(grid[index + 1] for index, cell in enumerate(grid) if cell.text == "Because")
        self.assertEqual((because.text, list(because)), ("builder", []))
        # Runs on names machines, so its words take the machine colors and never a staff color.
        runs_on = next(grid[index + 1] for index, cell in enumerate(grid) if cell.text == "Runs on")
        self.assertEqual([(span.get("class"), span.text) for span in runs_on.iter("span")], [("machine", "builder")])
        for label, role, color, name in (("Showrunner", "showrunner", "#a379fd", "helper"),
                                         ("Worker", "worker", "#ff0404", "builder")):
            index = next(index for index, cell in enumerate(grid) if cell.tag == "dt" and "".join(cell.itertext()) == label)
            span = grid[index].find("span")
            assert span is not None
            self.assertEqual((span.get("data-color-text"), span.get("style")), (f"role.{role}", f"color:{color}"))
            self.assertEqual(grid[index + 1].findtext("span"), name)
        self.assertEqual(grid[0].findtext("span"), "builder")

    def test_a_bump_actor_shows_no_mark_in_the_running_table(self) -> None:
        # nate, 11-30 (List 919): with the Moved column removed, a bump actor shows no mark and no tooltip.
        members = (staff.StaffRow(staff.StaffId("showrunner-id"), "showrunner", "builder", staff.StaffRoot(),
                                 current_session=staff.StaffId("showrunner-session")),
                   staff.StaffRow(staff.StaffId("unit-id"), "unit", "builder", staff.StaffRoot(),
                                  current_session=staff.StaffId("unit-session")))
        move = {"kind": "bump", "who": "builder", "who_id": "unit-id", "from_place": 2, "to_place": 1, "at": "12:22 PST"}
        mark = str(self.page_expression("(()=>{" + self.role_setup(members)
            + "renderWalk(data);return $('walk').innerHTML;})()",
            {"walk": [{"name": "Compile", "queued": True, "last_move": move}]}, walk=True))
        root = ElementTree.fromstring(f"<root>{mark}</root>")
        self.assertIsNone(root.find(".//span[@class='move-mark']"))
        self.assertEqual([span for span in root.iter("span") if span.text == "builder"
                          and span.get("data-color-text") == "role.unit-director"], [])

    def test_builds_page_has_no_navigation_or_framing_restriction(self) -> None:
        page = Path(memory_feed.__file__).with_name("memory_live.html").read_text()
        self.assertIn("<title>Builds</title>", page)
        self.assertIn('<h1 class="page-title">Builds</h1>', page_frame.template(page, "Builds", "builds"))
        elements: list[tuple[str, dict[str, str]]] = []

        def collect(tag: str, attrs: list[tuple[str, str | None]]) -> None:
            elements.append((tag, {key: value or "" for key, value in attrs}))

        parser = HTMLParser()
        parser.handle_starttag = collect
        parser.feed(page)
        self.assertNotIn("nav", [element[0] for element in elements])
        for tag, attributes in elements:
            if tag == "a" and not attributes.get("href", "").startswith("#"):
                self.assertEqual(attributes.get("target"), "_top")
            if tag == "meta":
                self.assertNotEqual(attributes.get("http-equiv", "").lower(), "x-frame-options")
                self.assertNotIn("frame-ancestors 'none'", attributes.get("content", "").lower())

    def test_time_cells_and_tooltip_heads_use_short_times_without_a_wait_prefix(self) -> None:
        for elapsed, expected in ((0, "0s"), (29, "29s"), (30, "30s"),
                                  (60, "1m"), (2580, "43m"), (3600, "1h"), (4200, "1h 10m"), (86400, "1d"), (183600, "2d 3h")):
            with self.subTest(elapsed=elapsed):
                data = {"total": 64, "cap": 48, "taken": 4, "read_at": 200_000,
                    "walk": [{"name": "running", "queued": True, "started_at": 200_000 - elapsed,
                              "used": 1, "reserved": 0, "counted": 1}],
                    "waiters": [{"name": "queued", "since": 200_000 - elapsed, "detail": "fixture",
                                 "pid": 200, "need": 1, "reason": "free memory"}]}
                rendered = self.page_expression("(renderWalk(data), $('walk').innerHTML)", data, walk=True)
                root = ElementTree.fromstring(f"<root>{rendered}</root>")
                self.assertEqual(root.findtext(".//tr[@data-tip='row:fixture-run-0']/td[@class='duration']"), expected)
                self.assertEqual(root.findtext(".//tr[@data-tip='wait:fixture-wait-0']/td[@class='duration']"), expected)
                for key in ("row:fixture-run-0", "wait:fixture-wait-0"):
                    html = str(self.page_expression(f"tooltipHtml('{key}', data)", data, walk=True))
                    head = ElementTree.fromstring(html)
                    self.assertEqual(head[0].get("class"), "title")
                    state = "waiting" if key.startswith("wait:") else "running"
                    self.assertEqual(head[1].text, f"{state} {expected}")
                    self.assertNotIn("ago", html)
                for kind, collection in (("row", "walk"), ("wait", "waiters")):
                    moved = self.page_expression(
                        f"(() => {{const row=data.{collection}[0]; row.key='same-step'; "
                        + f"data.{collection}.unshift({{...row,key:'new-step',name:'new step'}}); "
                        + f"return tooltipRows('{kind}:same-step',data)[0].label;}})()", data)
                    self.assertEqual(moved, "running" if kind == "row" else "queued")

    def test_queued_titles_share_the_header_row_and_free_shows_in_the_waiting_title(self) -> None:
        for revision, expected in (("", "Queued, in order of submission"), ("moved", "Waiting, in queue order")):
            with self.subTest(revision=revision):
                data = {"total": 64, "cap": 48, "taken": 4, "read_at": 200, "move_revision": revision,
                    "walk": [{"name": "running", "queued": True}, {"name": "second running", "queued": True}],
                    "waiters": [{"name": "first", "since": 100, "detail": "research", "pid": 200}]}
                running_title, rendered = cast(list[str], self.page_expression(
                    "(renderWalk(data), [$('walk-title').textContent, $('walk').innerHTML])", data, walk=True))
                self.assertEqual(running_title, "Running, in start order (2)")
                root = ElementTree.fromstring(f"<root>{rendered}</root>")
                chart = root.find("./div[@class='walk-chart']")
                assert chart is not None
                header = chart.find("./div[@class='walk-chart-head queue-head']")
                assert header is not None
                title = header.find("./span[@class='queue-title section-head']")
                assert title is not None
                self.assertEqual("".join(title.itertext()), f"{expected} (1)")
                self.assertEqual(title.get("data-tip"), "queuehead")
                # List 1092: Free shows in the Waiting title row; no Free row exists.
                self.assertIsNone(chart.find("./div[@class='wrow room']"))
                free = header.find("./div[@class='row-memory']")
                assert free is not None
                self.assertEqual(free.get("data-tip"), "room")
                children = list(chart)
                self.assertEqual(children[children.index(header) - 1].get("data-run"), "fixture-run-1")
                self.assertEqual(children[children.index(header) + 1].get("data-tip"), "wait:fixture-wait-0")
                table_rows = root.findall(".//tbody/tr")
                self.assertEqual([row.get("class") for row in table_rows],
                                 ["", "", "queue-head", "wait wait-first"])
                self.assertEqual(root.findtext(".//tr[@data-tip='wait:fixture-wait-0']/td[@class='place']"), "1")
                self.assertEqual(root.findtext(".//div[@data-tip='wait:fixture-wait-0']//span[@class='name']"), "first")
                self.assertEqual(step_text(root, ".//tr[@data-tip='wait:fixture-wait-0']/th[@class='step']"), "")

    def test_running_tooltip_and_queue_heading_keep_their_own_space(self) -> None:
        chrome = shutil.which("google-chrome")
        if chrome is None:
            self.skipTest("Chrome is required for the Running card layout check.")
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        reading = fixture.guest_gate_page()
        script = """
try {
const reading = __READING__;
const guest = reading.walk.find(row => row.guest_run);
const run = {...guest, key:'layout-run', guest_run:undefined, machine:'hana-gpu', assignment_target:'hana-gpu',
  title:{unit:'',step:'research · test affected and selected modules'}, started_at:reading.read_at - 2340,
  run_folder:{kind:'RunFolderNotReported'}, targets:[], runs_on:'', because:''};
const ram = {...reading.ram, build_covered_bytes:0, queued_builds_bytes:0, room_bytes:8 * GIB};
const waiters = Array.from({length:36}, (_, index) => ({
  key:'layout-wait-' + index, name:'fixture: build', since:reading.read_at - 30, need:2,
  move:{row_id:'layout-wait-' + index},
}));
queueHighlight = waiters[0].move.row_id;
render({...reading, ram, walk:[run, guest], waiters, held_places:[]});
document.body.style.paddingBottom = '100vh';
const row = document.querySelector('tr[data-tip="row:layout-run"]');
const neighbor = document.querySelector('tr[data-tip="row:' + guest.key + '"]');
const bounds = element => element.getBoundingClientRect();
const hover = () => row.dispatchEvent(new PointerEvent('pointermove', {bubbles:true, pointerType:'mouse',
  clientX:bounds(row.querySelector('.step')).left + 4, clientY:bounds(row).top + 10}));
scrollBy(0, bounds(row).top - 120);
hover();
// Leave room above the first row but too little room above its headings.
scrollBy(0, bounds(row).top - bounds(tip.firstElementChild).height - 20);
hover();
const overlaps = (a, b) => a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;
const card = bounds(tip.firstElementChild);
const runningHeadings = bounds(document.querySelector('.walk-table thead'));
const title = tip.querySelector('dt.title');
const range = document.createRange();
range.selectNodeContents(title);
// The line clamp keeps the hidden lines in the range. Measure only the lines in the title box.
const lines = [...range.getClientRects()].filter(box => box.bottom <= bounds(title).bottom);
const heading = document.querySelector('.queue-title');
const bar = heading.parentElement.querySelector('.roomb');
const titleStatus = bounds(tip.querySelector('dd.title'));
const highlighted = document.querySelector('.wrow.queue-highlight');
const band = document.querySelector('.queue-emphasis');
const runningCard = row.closest('.card');
const cardStyle = getComputedStyle(runningCard);
const lastBadge = Math.max(...[...runningCard.querySelectorAll('.machine-key .machine-badge')]
  .map(badge => bounds(badge).bottom));
const measured = {
  rowOverlap:overlaps(card, bounds(row)) || overlaps(card, bounds(neighbor)),
  columnHeadingOverlap:overlaps(card, runningHeadings),
  highlightOffset:Math.round(bounds(band).top - bounds(highlighted).top),
  titleLines:new Set(lines.map(box => box.top)).size, titleStatusOverlap:lines.some(box => overlaps(box, titleStatus)),
  headingOverlap:[...heading.children].some(text => overlaps(bounds(text), bounds(bar))),
  sameBand:getComputedStyle(heading.parentElement, '::before').backgroundColor
    === getComputedStyle(document.querySelector('.walk-head')).backgroundColor,
  bottomPaddingMatches:cardStyle.paddingBottom === cardStyle.paddingLeft,
  legendClearance:Math.round(bounds(runningCard).bottom - parseFloat(cardStyle.borderBottomWidth) - lastBadge),
  titleWidth:bounds(title).width, textWidth:range.getBoundingClientRect().width,
  cardWidth:card.width, statusWidth:titleStatus.width,
};
const walk = document.querySelector('#walk');
const showBand = (cap, used, room) => {
  render({...latest, cap, room, taken:used, ram:{...ram, cap_bytes:cap * GIB, build_covered_bytes:used * GIB, room_bytes:room * GIB}});
  stopCapMotion();
  fitLabels();
  const head = walk.querySelector('.walk-chart .queue-head'), title = head.querySelector('.queue-title');
  const [words, count] = title.children;
  const label = head.querySelector('.free-amount'), box = bounds(label), room_ = bounds(head.querySelector('.roomb'));
  const middle = part => (bounds(part).top + bounds(part).bottom) / 2 - (bounds(head).top + bounds(head).bottom) / 2;
  const memory = head.querySelector('.track'), column = walk.querySelector('.walk-table tr.queue-head .step');
  const twoLines = bounds(memory).top >= bounds(title).bottom;
  const near = (a, b) => Math.abs(a - b) <= 1;
  const inside = label.classList.contains('in-bar');
  return {lines:twoLines ? 2 : 1, height:bounds(head).height,
    side:inside && near(box.left + box.right, room_.left + room_.right) && room_.left + 6 <= box.left + 0.1 ? 'inside'
      : !inside && near(room_.left - box.right, 6) ? 'left' : !inside && near(box.left - room_.right, 6) ? 'right' : 'wrong',
    centered:near(middle(column), 0) && near(middle(label), middle(memory))
      && (twoLines ? near(middle(title) + middle(memory), 0) : near(middle(title), 0) && near(middle(memory), 0)),
    sameHeight:near(bounds(head).height, bounds(column.parentElement).height),
    touches:[box, room_].some(part => overlaps(bounds(title), part)),
    wordsCut:words.scrollWidth > words.clientWidth,
    countCut:count.scrollWidth > Math.ceil(bounds(count).width) || bounds(count).right > bounds(title).right + 0.5
      || bounds(title).right > bounds(column.parentElement).left,
    barClear:bounds(title).right + 6 < room_.left,
    place:[bounds(memory).left, bounds(memory).width, bounds(walk.querySelector('.walk-table')).left].map(Math.round)};
};
measured.bands = {idle:showBand(28, 0, 28), busy:showBand(28, 16, 12), nearTitle:showBand(11.5, 10.5, 1),
  narrow:showBand(28, 27, 1), right:showBand(28, 0.5, 1)};
document.body.style.width = '390px';
measured.phone = {idle:showBand(28, 0, 28), busy:showBand(28, 27, 1)};
document.querySelector('#result').textContent = JSON.stringify(measured);
} catch (error) { document.querySelector('#result').textContent = JSON.stringify({error:String(error.stack)}); }
""".replace("__READING__", memory_feed.page_json(reading))
        with tempfile.TemporaryDirectory(prefix="running-card-layout-") as folder:
            page = Path(folder) / PAGE_NAME
            document = memory_feed.page_document(0).replace("</body>",
                '<output id="result"></output><script>' + script + '</script></body>')
            _ = page.write_text(document, encoding="utf-8")
            result = chrome_page_dom(chrome, page.as_uri(), (1440, 1400))
        self.assertEqual(result.returncode, 0, result.stderr)
        output = result.stdout.partition('<output id="result">')[2].partition("</output>")[0]
        measured = cast(dict[str, object], json.loads(output))
        self.assertNotIn("error", measured, measured)
        for check, expected in (("rowOverlap", False), ("columnHeadingOverlap", False), ("highlightOffset", 0),
                                ("titleLines", 1), ("titleStatusOverlap", False),
                                ("headingOverlap", False), ("sameBand", True),
                                ("bottomPaddingMatches", True), ("legendClearance", 18)):
            with self.subTest(check=check):
                self.assertEqual(measured[check], expected, measured)
        bands = cast(dict[str, dict[str, object]], measured["bands"])
        phone = cast(dict[str, dict[str, object]], measured["phone"])
        # A Free bar or an amount near the full title goes to a second line. The words end in an ellipsis only on a phone.
        for name, band, lines, side, words_cut in (
                ("idle", bands["idle"], 2, "inside", False), ("busy", bands["busy"], 1, "inside", False),
                ("near title", bands["nearTitle"], 2, "left", False), ("narrow", bands["narrow"], 1, "left", False),
                ("right", bands["right"], 2, "right", False),
                ("phone idle", phone["idle"], 2, "left", True), ("phone busy", phone["busy"], 2, "left", True)):
            with self.subTest(band=name):
                self.assertEqual(band, {"lines": lines, "height": 60 if lines == 2 else 44, "side": side, "centered": True,
                                        "sameHeight": True, "touches": False, "wordsCut": words_cut, "countCut": False,
                                        "barClear": band["barClear"], "place": band["place"]})
        # Near the title, only the amount is too near: the bar has its space.
        self.assertTrue(bands["nearTitle"]["barClear"])
        # The memory use does not move the tracks or the table.
        self.assertEqual(bands["idle"]["place"], bands["busy"]["place"])

    def test_running_and_queued_names_color_only_the_leading_unit(self) -> None:
        names = staff_names.StaffNames(staff.StaffSnapshot((
            staff.StaffRow(staff.StaffId("builder"), "unit", "builder", staff.StaffRoot(),
                           current_session=staff.StaffId("builder")),
            staff.StaffRow(staff.StaffId("builds"), "showrunner", "builds", staff.StaffRoot(),
                           current_session=staff.StaffId("builds")),
        )))
        setup = "globalThis.window=globalThis;" + staff_names.script(names.registry())[8:-9]
        step = {"name": "builder builds", "unit": "builder", "showrunner": "builds"}
        owned_step = {**step, "name_parts": [{"kind": "staff", "text": "builder"},
                                            {"kind": "text", "text": " builds"}]}
        data = {"total": 64, "cap": 48, "taken": 4, "read_at": 200,
                "walk": [{**owned_step, "queued": True},
                         {"name": "builder builds", "queued": True},
                         {**step, "queued": True, "name_parts": [{"kind": "text", "text": "builder builds"}]},
                         {**owned_step, "kind": "mac-build", "machine": "mac", "used": 1.5}],
                "waiters": [{**step, "since": 100}]}
        rendered = self.page_expression("(()=>{" + setup + "renderWalk(data);return $('walk').innerHTML;})()",
                                        data, walk=True)
        root = ElementTree.fromstring(f"<root>{rendered}</root>")
        self.assertEqual(root.findall(".//table//*[@class='unit']"), [])
        for key in ("row:fixture-run-0", "row:fixture-run-2", "row:fixture-run-3", "wait:fixture-wait-0"):
            with self.subTest(row=key):
                label = root.find(f".//div[@data-tip='{key}']/span[@class='row-label']")
                assert label is not None
                name = label.find("./span/span[@class='name']")
                assert name is not None
                self.assertEqual(len(name), 1)
                self.assertEqual(name[0].get("data-color-text"), "role.unit-director")
                self.assertEqual(name[0].text, "builder")
                self.assertIsNone(name[0].tail)
                owner = label.find("./span[@class='owner']/span")
                assert owner is not None
                self.assertEqual(owner.get("data-color-text"), "role.showrunner")
                self.assertEqual(owner.text, "builds")
        name = root.find(".//div[@data-run='fixture-run-1']/span/span/span[@class='name']")
        assert name is not None
        self.assertEqual(len(name), 0)
        self.assertEqual(name.text, "builder builds")

    def test_row_tooltip_uses_the_recorded_verify_step(self) -> None:
        data: dict[str, object] = {"total": 64, "cap": 48, "taken": 4, "read_at": 200,
            "walk": [{"name": "demo nextest", "queued": True, "started_at": 100, "used": 1,
                      "reserved": 0, "counted": 1, "verify": {"verb": "final", "step": "nextest",
                          "call": "verify final demo", "position": 2, "total": 2}}],
            "waiters": [{"name": "demo clippy", "since": 100, "need": 1, "reason": "free memory",
                         "verify": {"verb": "example", "step": "clippy", "position": 1, "total": 1,
                                    "call": "verify example demo · 14 filters"}},
                        {"name": "rust-analyzer", "since": 100, "need": 1, "reason": "free memory"},
                        {"name": "demo check", "unit": "builder", "detail": "checkout",
                         "title": {"unit": "builder", "step": "demo check"},
                         "since": 100, "need": 1,
                         "why": "the build in the same Cargo folder",
                         "reason": "waits for the build in the same Cargo folder",
                         "verify": {"verb": "check", "step": "check", "position": 1, "total": 1,
                                    "call": "verify check demo"}},
                        {"kind": "build-step", "name": "demo build", "unit": "builder",
                         "title": {"unit": "builder", "step": "demo build"},
                         "since": 100, "need": 0, "reason": "waits for memory",
                         "verify": {"verb": "build", "step": "build", "position": 1, "total": 1,
                                    "call": "verify build demo"}}]}
        rendered = self.page_expression("(renderWalk(data), $('walk').innerHTML)", data, walk=True)
        root = ElementTree.fromstring(f"<root>{rendered}</root>")
        # List 1093: the table has no Verify column; the row tooltip keeps the Step line.
        # List 1086: the call is only in the Step cell tooltip.
        self.assertEqual(root.findall(".//*[@class='verify']"), [])
        for key, step in (
            ("row:fixture-run-0", "nextest (2 of 2)"),
            ("wait:fixture-wait-0", "clippy"),
            ("wait:fixture-wait-1", ""),
            ("wait:fixture-wait-2", "check"),
            ("wait:fixture-wait-3", "build"),
        ):
            with self.subTest(key=key):
                tip = str(self.page_expression(f"tooltipHtml('{key}', data)", data, walk=True))
                grid = ElementTree.fromstring(tip)
                labels = {cell.text: "".join(grid[index + 1].itertext()) for index, cell in enumerate(grid) if cell.tag == "dt"}
                self.assertEqual(labels.get("Step", ""), step)
                self.assertNotIn("Call", labels)
        self.assertEqual(root.findtext(".//div[@data-tip='wait:fixture-wait-2']//span[@class='wait-note']"),
                         "waits for the build in the same Cargo folder")
        for key, name in (("wait:fixture-wait-2", "demo check"), ("wait:fixture-wait-3", "demo build")):
            row = root.find(f".//tr[@data-tip='{key}']")
            assert row is not None
            self.assertEqual(step_text(row, "th[@class='step']"), name)
            self.assertEqual(root.findtext(f".//div[@data-tip='{key}']//span[@class='name']"), "builder")

    def test_step_cell_tooltip_shows_the_command_in_parts_and_groups_the_filters(self) -> None:
        filters = ["panel_frame_short_end", "panel_frame_new_card", "panel_frame_startup", "wake_counts", "text_feed"]
        command = {"program": "verify", "verb": "lint", "packages": ["hana"], "options": [["--mac", "screenshots"], ["--no-cache", ""]],
                   "lists": [{"flag": "--filter", "values": filters}]}
        data: dict[str, object] = {"total": 64, "cap": 48, "taken": 4, "read_at": 200,
            "walk": [{"name": "hana lint", "queued": True, "started_at": 100, "used": 1, "reserved": 0, "counted": 1,
                      "command": command, "verify": {"verb": "lint", "step": "mend", "call": "verify lint hana",
                                                     "position": 1, "total": 2}}],
            "waiters": [{"name": "hana test", "since": 100, "need": 1, "reason": "free memory",
                         "command": {**command, "verb": "test", "options": []},
                         "verify": {"verb": "test", "step": "nextest", "call": "verify test hana",
                                    "position": 1, "total": 1}},
                        {"name": "rust-analyzer", "since": 100, "need": 1, "reason": "free memory"}]}
        rendered = self.page_expression("(renderWalk(data), $('walk').innerHTML)", data, walk=True)
        root = ElementTree.fromstring(f"<root>{rendered}</root>")
        for key, tip in (("row:fixture-run-0", "call:row:fixture-run-0"), ("wait:fixture-wait-0", "call:wait:fixture-wait-0"),
                         ("wait:fixture-wait-1", None)):
            with self.subTest(key=key):
                cell = root.find(f".//tr[@data-tip='{key}']/th[@class='step']")
                assert cell is not None
                self.assertEqual(cell.get("data-tip"), tip)
        for key, title, fields in (
            ("row:fixture-run-0", ["mend", "running"],
             [("Program", "verify"), ("Verb", "lint"), ("Package", "hana"), ("Current step", "mend (1 of 2)"),
              ("--mac", "screenshots"), ("Flag", "--no-cache")]),
            ("wait:fixture-wait-0", ["nextest", "waiting"], [("Program", "verify"), ("Verb", "test"), ("Package", "hana")]),
        ):
            with self.subTest(tip=key):
                html = str(self.page_expression(f"pageTooltipHtml('call:{key}', data)", data, walk=True))
                grid = ElementTree.fromstring(html.replace("<wbr>", ""))
                self.assertEqual(grid.get("class"), "tip call-tip")
                self.assertEqual([grid[0].text, grid[1].text], title)
                self.assertEqual(["".join(cell.itertext()) for cell in grid if cell.get("class") == "section"],
                                 ["Command", "Filters 5 tests"])
                self.assertEqual([(cell.text, grid[index + 1].text) for index, cell in enumerate(grid)
                                  if cell.tag == "dt" and not cell.get("class")], fields)
                items = grid.find("./dd[@class='items']")
                assert items is not None
                self.assertEqual([(line.get("class"), "".join(line.itertext())) for line in items], [
                    ("stem", "panel_frame_… 3"), ("leaf", "…short_end"), ("leaf", "…new_card"), ("leaf", "…startup"),
                    ("one", "wake_counts"), ("one", "text_feed")])
        self.assertEqual(self.page_expression("pageTooltipHtml('call:wait:fixture-wait-1', data)", data, walk=True), "")

    def test_running_rows_color_the_stage_done_and_duration(self) -> None:
        data: dict[str, object] = {"total": 64, "cap": 48, "taken": 4, "read_at": 3700, "waiters": [],
            "walk": [{"name": "build", "queued": True, "started_at": 3700 - 300, "used": 1, "reserved": 0, "counted": 1,
                      "progress": {"kind": "RowProgress", "phase": "building", "done": 1, "total": 4, "unit": "crates"}},
                     {"name": "test", "queued": True, "started_at": 100, "used": 1, "reserved": 0, "counted": 1,
                      "progress": {"kind": "RowProgress", "phase": "testing", "done": 4, "total": 4, "unit": "tests"}},
                     {"name": "other", "queued": True, "used": 1, "reserved": 0, "counted": 1}]}
        rendered = self.page_expression("(renderWalk(data), $('walk').innerHTML)", data, walk=True)
        root = ElementTree.fromstring(f"<root>{rendered}</root>")
        cells = {key: {cell.get("class"): cell for cell in row} for key in ("row:fixture-run-0", "row:fixture-run-1", "row:fixture-run-2")
                 if (row := root.find(f".//tr[@data-tip='{key}']")) is not None}
        building, testing, other = (cells[f"row:fixture-run-{index}"] for index in range(3))
        self.assertEqual([building["place"].get("data-stage"), testing["place"].get("data-stage"), other["place"].get("data-stage")],
                         ["building", "testing", None])
        # Done goes from 30% of the stage color at 0% done to the full color at 100% done.
        self.assertEqual([building["done"].get("style"), testing["done"].get("style"), other["done"].get("style")],
                         ["--done-mix:47.5%", "--done-mix:100.0%", None])
        # Dur is green at 5 minutes and full red at 60 minutes or more.
        self.assertEqual(building["duration"].get("style"), "--dur-h:127.5;--dur-s:60.0%;--dur-l:55.0%")
        self.assertEqual(testing["duration"].get("style"), "--dur-h:4.0;--dur-s:92.0%;--dur-l:56.0%")
        self.assertIsNone(other["duration"].get("data-dur"))

    def test_running_duration_turns_yellow_at_20_minutes_and_red_after_40_minutes(self) -> None:
        cases = (
            (20 * 60 - 1, "--dur-h:105.0;--dur-s:60.0%;--dur-l:55.0%"),
            (20 * 60, "--dur-h:58.0;--dur-s:88.0%;--dur-l:57.0%"),
            (40 * 60, "--dur-h:46.0;--dur-s:88.0%;--dur-l:57.0%"),
            (40 * 60 + 1, "--dur-h:4.0;--dur-s:55.0%;--dur-l:64.0%"),
        )
        read_at = 3700
        data = {"total": 64, "cap": 48, "taken": 4, "read_at": read_at, "waiters": [],
                "walk": [{"name": f"run at {seconds} seconds", "queued": True, "started_at": read_at - seconds,
                          "used": 1, "reserved": 0, "counted": 1} for seconds, _ in cases]}
        rendered = self.page_expression("(renderWalk(data), $('walk').innerHTML)", data, walk=True)
        root = ElementTree.fromstring(f"<root>{rendered}</root>")
        for index, (seconds, style) in enumerate(cases):
            with self.subTest(seconds=seconds):
                cell = root.find(f".//tr[@data-tip='row:fixture-run-{index}']/td[@class='duration']")
                assert cell is not None
                self.assertEqual(cell.get("data-dur"), "")
                self.assertEqual(cell.get("style"), style)

    def test_a_waiting_row_note_shows_only_its_reason_and_the_hover_shows_the_job_start(self) -> None:
        started = "10:14 PST · 1h 10m ago"
        held = "natedev is held by fps for Phase 3 timing; waiting for release"
        data: dict[str, object] = {"total": 64, "cap": 48, "taken": 4, "read_at": 200, "walk": [],
            "waiters": [{"name": "hana CI: build", "since": 100, "need": 1, "reason": "free memory",
                         "job_start": started},
                        {"name": "hana CI: test", "since": 110, "need": 1, "why": "build hold", "reason": held,
                         "job_start": started},
                        {"name": "claude gate", "since": 120, "need": 1, "why": "machine choice",
                         "reason": "waits for a machine choice"}]}
        rendered = self.page_expression("(renderWalk(data), $('walk').innerHTML)", data, walk=True)
        root = ElementTree.fromstring(f"<root>{rendered}</root>")
        self.assertEqual(root.findtext(".//div[@data-tip='wait:fixture-wait-2']//span[@class='wait-note']"),
                         "waits for a machine choice")
        self.assertNotIn("job started", str(rendered))
        self.assertNotIn(started, str(rendered))
        for key, note in (("wait:fixture-wait-0", "free memory"), ("wait:fixture-wait-1", held)):
            with self.subTest(key=key):
                self.assertEqual(root.findtext(f".//div[@data-tip='{key}']//span[@class='wait-note']"), note)
                grid = ElementTree.fromstring(str(self.page_expression(f"tooltipHtml('{key}', data)", data, walk=True)))
                labels = {cell.text: "".join(grid[index + 1].itertext()) for index, cell in enumerate(grid) if cell.tag == "dt"}
                self.assertEqual(labels["Job start"], started)
                self.assertNotIn("Order", labels)

    def test_a_follower_shows_its_blocker_and_reason_below_the_label(self) -> None:
        reason = "behind builds: test-affected, which waits for 1 of 1 hana runs on natedev"
        data: dict[str, object] = {"total": 64, "cap": 48, "taken": 4, "read_at": 200, "walk": [],
            "waiters": [{"name": "builds: test-affected", "since": 100, "need": 8,
                         "reason": "1 of 1 hana runs on natedev"},
                        {"name": "queue: verify hana", "since": 110, "need": 4,
                         "reason": reason, "show_reason": True}]}
        rendered = self.page_expression("(renderWalk(data), $('walk').innerHTML)", data, walk=True)
        root = ElementTree.fromstring(f"<root>{rendered}</root>")
        self.assertEqual(root.findtext(".//div[@data-tip='wait:fixture-wait-1']//span[@class='wait-note']"), reason)

    def test_cargo_and_gate_calls_show_only_in_the_step_cell_tooltip(self) -> None:
        nextest: dict[str, object] = {"program": "cargo", "verb": "nextest", "packages": ["demo"],
                                      "options": [["", "run"]], "lists": []}
        gate: dict[str, object] = {"program": "gate.py", "verb": "", "packages": [],
                                   "options": [["--tests-only", ""]], "lists": []}
        data = {"walk": [{"name": "demo nextest", "queued": True, "used": 1, "reserved": 0,
                          "call": "cargo nextest run -p demo", "command": nextest}],
                "waiters": [{"kind": "build-step", "name": "demo test all", "need": 0,
                             "call": "gate.py --tests-only", "command": gate}]}
        rendered = self.page_expression("(renderWalk(data), $('walk').innerHTML)", data, walk=True)
        root = ElementTree.fromstring(f"<root>{rendered}</root>")
        for key, program in (("row:fixture-run-0", "cargo"), ("wait:fixture-wait-0", "gate.py")):
            with self.subTest(key=key):
                # List 1086: the row tooltip has no Call line; the Step cell tooltip shows the call in parts.
                tip = ElementTree.fromstring(str(self.page_expression(f"tooltipHtml('{key}', data)", data, walk=True)))
                self.assertNotIn("Call", [cell.text for cell in tip if cell.tag == "dt"])
                self.assertEqual(tip.findall(".//*[@class='call']"), [])
                step = root.find(f".//tr[@data-tip='{key}']/th[@class='step']")
                assert step is not None
                self.assertEqual(step.get("data-tip"), f"call:{key}")
                call = ElementTree.fromstring(str(self.page_expression(f"callTooltipHtml('{key}', data)", data, walk=True)))
                fields = {cell.text: "".join(call[index + 1].itertext()) for index, cell in enumerate(call) if cell.tag == "dt"}
                self.assertEqual(fields["Program"], program)

    def test_unavailable_memory_keeps_the_verify_tooltip_fields(self) -> None:
        verify = {"verb": "final", "step": "nextest", "position": 2, "total": 2, "call": "verify final demo"}
        row = {"name": "demo nextest", "about": "Checks the workspace targets and runs the selected tests", "changes": "", "verify": verify}
        mac = {**row, "kind": "mac-build", "used": {"kind": "MacMemoryUnavailable"}}
        folder = {"kind": "RecordedRunFolder", "path": "/Users/guest/build/7", "home": "/Users/guest"}
        data = {"walk": [mac, {**mac, "run_folder": folder},
                         {**mac, "program_memory": PROGRAM_MEMORY_PATH, "run_folder": folder},
                         {**mac, "program_memory": PROGRAM_MEMORY_PATH, "used": None}],
                "waiters": [{**row, "head_room": {"unavailable": True}}]}
        # List 913: the title shows the run state, never unavailable.
        missing = ("Memory", "no memory reading")
        machine = ("Runs on", "mac")
        path = ("Folder", "~/build/7")
        for key, state, fields in (("row:fixture-run-0", "running", [missing]),
                                   ("row:fixture-run-1", "running", [path, missing]),
                                   ("row:fixture-run-2", "running", [machine, path, missing]),
                                   ("row:fixture-run-3", "running", [machine, missing, ("In queue cap", "no")]),
                                   ("wait:fixture-wait-0", "waiting", [])):
            with self.subTest(key=key):
                rows = cast(list[dict[str, object]], self.page_expression(f"tooltipRows('{key}', data)", data))
                tokens = [("Tokens", "—")] if state == "running" else []
                self.assertEqual([(row["label"], row["value"]) for row in rows],
                                 [("demo nextest", state), *tokens, ("Step", "nextest (2 of 2)"), *fields])
                self.assertNotIn("unavailable", str(rows))

    def test_the_done_column_uses_each_counter_and_preserves_unknown_progress(self) -> None:
        for phase, unit, done, total, percent, expected in (
            ("building", "units", 7, 10, 70, "70.0%"),
            ("testing", "modules", 722, 727, None, "99.3%"),
            ("testing", "tests", 0, 12, 0, "0.0%"),
            ("testing", "modules", 12, 12, 100, "100.0%"),
            ("testing", "modules", 11, 12, 100, "99.9%"),
        ):
            counter: dict[str, object] = {"kind": "RowProgress", "phase": phase, "unit": unit,
                                         "done": done, "total": total}
            if percent is not None:
                counter["percent"] = percent
            with self.subTest(counter=counter):
                data = {"total": 64, "cap": 48, "taken": 4, "read_at": 200, "waiters": [],
                        "walk": [{"name": "counter", "queued": True, "progress": counter},
                                 {"name": "unknown", "queued": True, "progress": {"kind": "NoProgress"}}]}
                rendered = self.page_expression("(renderWalk(data), $('walk').innerHTML)", data, walk=True)
                root = ElementTree.fromstring(f"<root>{rendered}</root>")
                row = root.find(".//tr[@data-tip='row:fixture-run-0']")
                assert row is not None
                self.assertEqual(row[0].text, phase)
                self.assertEqual(row[1].get("class"), "done")
                self.assertEqual(row[1].text, expected)
                self.assertEqual(root.findtext(".//tr[@data-tip='row:fixture-run-1']/td[@class='done']"), "—")

    def test_running_and_waiting_steps_each_have_an_accessible_new_item_button(self) -> None:
        data = {"total": 64, "cap": 48, "taken": 4, "read_at": 200,
                "walk": [{"name": "Running <gate>", "queued": True},
                         {"name": "Mac nextest", "kind": "mac-build"},
                         {"name": "Mac offline", "kind": "mac-unavailable"},
                         {"name": "hana CI", "ci_label": "hana CI", "queued": True}],
                "waiters": [{"name": "Queued gate", "since": 100}]}
        rendered = self.page_expression("(renderWalk(data), $('walk').innerHTML)", data, walk=True)
        root = ElementTree.fromstring(f"<root>{rendered}</root>")
        buttons = root.findall(".//button[@class='row-add']")
        self.assertEqual([button.get("aria-label") for button in buttons],
                         ["New item for Running <gate>", "New item for Mac nextest", "New item for Mac offline",
                          "New item for hana CI", "New item for Queued gate"])
        rows = root.findall(".//tr")
        self.assertEqual([row[-2].find("button") for row in rows if row[-2].find("button") is not None], buttons)
        self.assertTrue(all([cell.get("class") for cell in row[-2:]] == ["row-action", "kill"] for row in rows))
        for button in buttons:
            icon = button.find("{http://www.w3.org/2000/svg}svg")
            assert icon is not None
            self.assertEqual(icon.get("class"), "lucide lucide-plus")

    def test_kept_places_and_runs_outside_the_queue_have_a_new_item_button(self) -> None:
        # List 595: no Builds row leaves nate with nothing that he can do.
        chrome = shutil.which("google-chrome")
        if chrome is None:
            self.skipTest("Chrome is required for the outside queue table.")
        outside = {"command": "cargo test", "owner": "queue", "unit": "", "pid": 4321, "start_time": 7,
                   "age_seconds": 60, "cpu_seconds": 12}
        reading = {"total": 64, "read_at": 200, "walk": [], "waiters": [], "held_places": [self.kept_place_row()],
                   "outside_queue": [outside], "ram": RAM_FIXTURE, "swap": SWAP_FIXTURE, "swap_by": []}
        script = self.role_setup() + """
const reading = __READING__;
renderWalk(reading);
renderOutsideQueue(reading);
const table = document.querySelector('#outside-queue-rows table');
document.querySelector('#result').textContent = JSON.stringify([
  [...table.tHead.rows[0].cells].map(cell => cell.textContent),
  [...table.tBodies[0].rows[0].cells].slice(-2).map(cell => cell.className),
  [...document.querySelectorAll('#walk .row-add, #outside-queue-rows .row-add')].map(button => button.ariaLabel),
  ['held:4242-99', 'outside:4321:7'].map(key => buildStepEvidence(
    key, reading, actionRow(key, reading), [], tooltipRows(key, reading), __LIMITS__).evidence.title)]);
""".replace("__READING__", json.dumps(reading)).replace("__LIMITS__", json.dumps(new_item_dialog.BUILD_EVIDENCE_LIMITS))
        with tempfile.TemporaryDirectory(prefix="row-action-") as folder:
            page = Path(folder) / PAGE_NAME
            document = memory_feed.page_document(0).replace("</body>",
                '<output id="result"></output><script>' + script + '</script></body>')
            _ = page.write_text(document, encoding="utf-8")
            result = chrome_page_dom(chrome, page.as_uri(), (1440, 900))
        self.assertEqual(result.returncode, 0, result.stderr)
        output = result.stdout.partition('<output id="result">')[2].partition("</output>")[0]
        self.assertEqual(cast(list[list[str]], json.loads(html.unescape(output))),
                         [["Command", "Owner", "Age", "Current CPU", "CPU total", "", ""],
                          ["row-action", "kill"],
                          ["New item for queue kept place", "New item for cargo test"],
                          ["queue kept place", "cargo test"]])

    def test_new_item_evidence_uses_the_readings_memory_and_tooltip(self) -> None:
        limits = new_item_dialog.BUILD_EVIDENCE_LIMITS
        long_title = "t" * (limits["title"] - 1) + "🚀 shortened"
        long_caption = "c" * (limits["text"] - 1) + "🚀 shortened"
        cases = ((31, 31.0, "Builds gate", "Test all modules"),
                 ("unavailable", None, "Builds gate", "Test all modules"),
                 (31, 31.0, long_title, long_caption))
        for cap, expected, title, caption in cases:
            with self.subTest(cap=cap, title_length=len(title)):
                gate_job = title == "Builds gate"
                step = {"name": title, "queued": True, "showrunner": "builds", "started_at": 100,
                        "used": 3, "reserved": 2, "about": caption, **({"changes": "main"} if gate_job else {})}
                rendered = cast(dict[str, object], self.page_expression(
                    "(() => {const capture = buildStepEvidence('row:fixture-run-0', data, data.walk[0], "
                    + "[{label:'Pid',value:'123'}], tooltipRows('row:fixture-run-0', data), "
                    + json.dumps(limits) + "); return {evidence:capture.evidence, preview:tipRowsHtml(capture.clippedTip)};})()",
                    {"cap": cap, "read_at": 200, "walk": [step]}, walk=True))
                evidence = new_item_dialog.read_evidence(rendered["evidence"])
                assert isinstance(evidence, new_item_dialog.BuildStepEvidence)
                self.assertEqual(evidence.step_id, "fixture-run-0")
                self.assertEqual(evidence.owner, "builds")
                self.assertEqual(evidence.captured_at, "1970-01-01T00:03:20.000Z")
                self.assertEqual(evidence.title, title[:limits["title"]])
                self.assertEqual(evidence.tip_title, evidence.title)
                self.assertEqual(evidence.cells, (new_item_dialog.BuildCell("Pid", "123"),))
                self.assertEqual(evidence.memory.queue_cap_gib, expected)
                self.assertEqual(evidence.memory.free_for_next_gib, 18.0)
                self.assertEqual(evidence.memory.cap_text, "31.0 GiB" if expected is not None else "unavailable")
                self.assertEqual(evidence.memory.free_text, "18.0 GiB")
                self.assertIn(new_item_dialog.MemorySegment("Build tools", 4, new_item_dialog.MemoryTone.TOOLS, "4.0 GiB"),
                              evidence.memory.segments)
                # List 557: a gate job shows no text about its work.
                self.assertEqual([entry for entry in evidence.tip if isinstance(entry, new_item_dialog.TipCaption)],
                                 [] if gate_job else [new_item_dialog.TipCaption(caption[:limits["text"]])])
                self.assertEqual(new_item_dialog.TipField("Changes", "main") in evidence.tip, gate_job)
                self.assertIn(new_item_dialog.TipField("Runs on", "natedev"), evidence.tip)
                # List 1086: the row memory bar shows the use, so the tooltip and its evidence have no Uses line.
                self.assertNotIn("Uses", [entry.label for entry in evidence.tip if isinstance(entry, new_item_dialog.TipField)])
                preview = ElementTree.fromstring(cast(str, rendered["preview"]))
                self.assertEqual(caption[:limits["text"]] in "".join(preview.itertext()), not gate_job)

    def test_new_item_evidence_includes_the_values_of_the_program_memory_chart(self) -> None:
        rendered = cast(dict[str, object], self.page_expression(
            "(() => {const capture = buildStepEvidence('row:hana', data, data.walk[0], [], "
            + "tooltipRows('row:hana', data), " + json.dumps(new_item_dialog.BUILD_EVIDENCE_LIMITS)
            + ", data.chart); return {evidence:capture.evidence, preview:tipRowsHtml(capture.clippedTip)};})()",
            {"read_at": 400, "zone": "Asia/Ho_Chi_Minh", "walk": [program_memory_row()],
             "chart": program_memory_fixture(started=True)}, walk=True))
        evidence = new_item_dialog.read_evidence(rendered["evidence"])
        assert isinstance(evidence, new_item_dialog.BuildStepEvidence)
        expected = (
            ("Peak run", "Nov 27, 2026 · 19:06 GMT+7"),
            ("Compile · Reserved", "5.0 GiB"),
            ("Compile · Elapsed", "8s"),
            ("Compile · Last sample", "4.0 GiB"),
            ("Compile · Peak run peak", "7.0 GiB"),
            ("Compile · Peak run hana crate compile", "4s"),
            ("Test · Reserved", "3.0 GiB"),
            ("Test · Elapsed", "6s"),
            ("Test · Now", "2.0 GiB"),
            ("Test · Peak run peak", "2.0 GiB"),
        )
        self.assertEqual(evidence.tip[-len(expected):], tuple(new_item_dialog.TipField(*pair) for pair in expected))
        preview = ElementTree.fromstring(cast(str, rendered["preview"]))
        self.assertEqual([element.text for element in list(preview)[-2 * len(expected):]],
                         [text for pair in expected for text in pair])
        # The preview has no chart; the only pictures are machine icons (nate, 12-16, L2918).
        self.assertEqual(len(list(preview.iter("svg"))), len(preview.findall(".//span[@role='img']/svg")))

    def test_a_token_wait_is_the_stage_of_its_running_row(self) -> None:
        row = memory_tests.ProgressKeepAsideTests.reservation("nextest", need=4 * GIB)
        memory = admission_records.MeasuredMemory(9 * GIB, anonymous=admission_records.AnonymousRunUse(GIB))
        counter = progress.parse_progress("Finished `test` profile in 29s\n" + progress.token_wait_line(4) + "\n")
        adjusted = gate.progress_memory(row, memory, gate.AttributedStepUse(memory.anonymous, True), counter,
            progress.NoMatchingProfile("no profile"), admission_policy_fixture())
        inputs = memory_tests.ProgressKeepAsideTests.inputs((row,), (adjusted,))
        stage = memory_feed.row_progress(inputs.running, progress.TOKEN_WAIT_REASON)
        self.assertEqual(stage, {"kind": "TokenWaitProgress", "stage": "waiting for jobserver tokens", "tokens": 4})
        running: dict[str, object] = {"name": "hana nextest", "queued": True, "progress": stage}
        data = {"total": 64, "cap": 48, "taken": 4, "read_at": 200, "waiters": [], "walk": [running]}
        rendered = self.page_expression("(renderWalk(data), $('walk').innerHTML)", data, walk=True)
        root = ElementTree.fromstring(f"<root>{rendered}</root>")
        cells = root.find(".//tr[@data-tip='row:fixture-run-0']")
        assert cells is not None
        # The Stage column shows a short word; the tooltip gives the full reason.
        self.assertEqual(cells[0].text, "waiting")
        self.assertEqual(cells[1].text, "—")
        running.update(used=1, reserved=0, counted=1)
        grid = ElementTree.fromstring(cast(str, self.page_expression("tooltipHtml('row:fixture-run-0', data)", data, walk=True)))
        fields = [(cell.text, grid[index+1].text) for index, cell in enumerate(grid) if cell.tag == "dt"]
        self.assertIn(("Stage", "waiting for jobserver tokens"), fields)

    def test_the_running_row_tooltip_shows_tokens_and_the_header_shows_the_pool(self) -> None:
        data = {"total": 64, "cap": 48, "taken": 4, "read_at": 200,
                "waiters": [{"name": "queued nextest", "need": 1, "since": 120}],
                "walk": [{"name": "hana nextest", "queued": True, "machine": "natedev", "pid": 10, "tokens": 3, "progress": {"kind": "NoProgress"}},
                         {"name": "mac nextest", "queued": True, "machine": "mac", "pid": 11, "progress": {"kind": "NoProgress"}},
                         {"name": "fixture between steps", "queued": True, "pid": 12, "between_steps": True},
                         {"name": "Mac", "kind": "mac-unavailable", "status": "The Mac reading failed."}]}
        rendered = self.page_expression("(renderWalk(data), $('walk').innerHTML)", data, walk=True)
        root = ElementTree.fromstring(f"<root>{rendered}</root>")
        self.assertIsNone(root.find(".//*[@class='tokens']"))
        tips = self.page_expression(
            "[...data.walk.map(row => 'row:'+row.key), ...data.waiters.map(row => 'wait:'+row.key)]"
            + ".map(key => tooltipRows(key,data).find(field => field.label === 'Tokens')?.value)", data, walk=True)
        self.assertEqual(tips, ["3", "—", None, None, None])
        with self.subTest(machine_filter="mac"):
            title, filtered = cast(list[str], self.page_expression(
                "(machineFilter = 'mac', renderWalk(data), [$('walk-title').textContent, $('walk').innerHTML])",
                data, walk=True))
            self.assertEqual(title, "Running, in start order (1)")
            rows = ElementTree.fromstring(f"<root>{filtered}</root>").findall(".//tbody/tr")
            self.assertEqual([row.get("data-tip") for row in rows], ["row:fixture-run-1"])
        for machine_filter, expected in (("mac", ["wait:fixture-wait-0"]), ("natedev", ["wait:fixture-wait-1"])):
            with self.subTest(off_machine_filter=machine_filter):
                waiters = [{"name": name, "need": 1, "since": 120, "targets": [], "off_targets": [machine]}
                           for name, machine in (("mac nextest", "mac"), ("hana nextest", "natedev"))]
                filtered = self.page_expression(f"(machineFilter = '{machine_filter}', renderWalk(data), $('walk').innerHTML)",
                                                {**data, "walk": [], "waiters": waiters}, walk=True)
                rows = ElementTree.fromstring(f"<root>{filtered}</root>").findall(".//tbody/tr")
                self.assertEqual([tip for row in rows if (tip := row.get("data-tip"))], expected)
        gib = 1024 ** 3
        for pool, expected in (({"kind": "TokenPool", "total": 31, "free": 4, "memory_floor_bytes": 12 * gib, "paused": True},
                                [("Total", "31"), ("Available", "4")]),
                               ({"kind": "TokenPoolUnavailable", "reason": "stevie exited 1"}, [("Status", "unavailable")])):
            with self.subTest(pool=pool):
                header = self.page_expression("(renderWalk(data), $('walk-tokens').innerHTML)",
                                              {**data, "tokens": pool}, walk=True)
                fields = ElementTree.fromstring(f"<dl>{header}</dl>")
                self.assertEqual(list(zip((row.text for row in fields.findall("dt")),
                                          (row.text for row in fields.findall("dd")), strict=True)), expected)
        tip = cast(list[str], self.page_expression("tipText('tokens',data)", {"token_counts": "steve cannot be asked.",
            "tokens": {"kind": "TokenPool", "total": 31, "free": 0, "memory_floor_bytes": 12 * gib, "paused": True}}))
        self.assertEqual(tip, ["Tokens", "Total  31\nAvailable  0\nJob capacity  one extra job per token\n"
                              + "Shared by  natedev cargo and nextest\nCI pool  separate\n"
                              + "Pause below  12.0 GiB\nPool  paused\nPer-build counts  unavailable\n"
                              + "Because  steve cannot be asked"])
        unavailable = self.page_expression("tipText('tokens',data)",
            {"tokens": {"kind": "TokenPoolUnavailable", "reason": "stevie exited 1"}})
        self.assertEqual(unavailable, ["Tokens  unavailable", ""])

    def test_the_mac_memory_note_follows_all_tooltip_fields(self) -> None:
        data = {"read_at": 200, "walk": [{"kind": "mac-build", "machine": "mac", "name": "hana nextest",
            "used": 3.5, "started_at": 100, "read_at": 190, "stage": {"kind": "MacTesting"},
            "progress": {"kind": "RowProgress", "phase": "testing", "unit": "tests", "done": 7, "total": 10, "percent": 70}}]}
        rows = cast(list[dict[str, object]], self.page_expression("tooltipRows('row:fixture-run-0', data)", data))
        self.assertEqual([(row["label"], row["value"]) for row in rows], [
            ("hana nextest", "running 2m"), ("Tokens", "—"), ("Runs on", "mac"),
            ("Reading age", "10s"), ("In queue cap", "no"), ("Testing", "7 of 10 tests · 70.0%")])

    def test_a_queued_run_with_an_empty_part_list_shows_its_own_use(self) -> None:
        data = {"read_at": 400, "walk": [{"name": "fixture: gate", "unit": "fixture", "showrunner": "fixture-production",
            "started_at": 100, "used": 4.7, "reserved": 0.5, "counted": 5.2, "queued": True, "keep_text": "",
            "parts": list[dict[str, object]]()}]}
        # List 1086: the row memory bar shows the use and the reserve; the tooltip does not repeat them.
        self.assertEqual(self.page_expression(BAR_AMOUNTS, data), ["4.7 GiB", "0.5 GiB"])
        rows = cast(list[dict[str, object]], self.page_expression("tooltipRows('row:fixture-run-0', data)", data))
        self.assertFalse({"Uses", "+ Build reserved", "= In queue cap"} & {row["label"] for row in rows})

    def program_memory_tip(self, memory: program_memory_feed.ProgramMemoryView, **row: object) -> ElementTree.Element:
        data = {"read_at": 400, "zone": "Asia/Ho_Chi_Minh", "walk": [{**program_memory_row(), **row}], "chart": memory}
        tip = ElementTree.fromstring(str(self.page_expression(
            "(programChart = {path:data.walk[0].program_memory, memory:data.chart}, buildsTooltipHtml('row:hana', data))",
            data, walk=True)))
        chart, = tip.findall("./dd/section/svg")
        self.assertEqual(self.chart_size(chart), ("344", "185"))
        # The chart text is 10 px high and its y is the middle, so each label is whole.
        _, top, _, height = map(float, chart.get("viewBox", "").split())
        for label in chart.findall(".//text"):
            middle = float(label.get("y", ""))
            self.assertTrue(top + 5 <= middle <= top + height - 5, f"{label.text} at {middle} is cut")
        return tip

    @staticmethod
    def chart_size(chart: ElementTree.Element) -> tuple[str, str]:
        _, _, width, height = chart.get("viewBox", "").split()
        return width, height

    @staticmethod
    def program_memory_table(tip: ElementTree.Element) -> list[list[str]]:
        return [["".join(cell.itertext()) for cell in row] for row in tip.iterfind(".//table//tr")]

    @staticmethod
    def program_memory_key(tip: ElementTree.Element) -> list[str]:
        return ["".join(item.itertext()) for item in tip.findall("./dd/div[@class='program-key']/span")]

    @staticmethod
    def reserve_points(tip: ElementTree.Element) -> list[tuple[float, float]]:
        line = tip.find(".//polyline[@class='program-reserve']")
        assert line is not None
        points = [point.split(",") for point in line.get("points", "").split()]
        return [(float(x), float(y)) for x, y in points]

    def test_program_memory_draws_both_phases_in_one_chart(self) -> None:
        tip = self.program_memory_tip(program_memory_fixture(started=True))
        self.assertEqual(self.program_memory_key(tip),
                         ["This run (live)", "Peak run · Nov 27, 2026 · 19:06 GMT+7", "Reserved"])
        self.assertEqual(self.program_memory_table(tip), [["", "Compile", "Test"], ["Reserved", "5.0 GiB", "3.0 GiB"],
                                                          ["Elapsed", "8s", "6s"], ["Now", "—", "2.0 GiB"]])
        words = list(tip.itertext())
        for word in ("Compile", "Test", "Now", "12s", "1m", "Peak run hana crate compile · 4s"):
            self.assertIn(word, words)
        self.assertEqual([(mark.get("data-series"), mark.get("data-phase"), mark.findtext("text"))
                          for mark in tip.findall(".//g[@class='program-peak']")],
                         [("past", "compile", "7.0"), ("past", "test", "2.0"), ("live", "compile", "4.0"), ("live", "test", "2.0")])
        self.assertEqual(len(tip.findall(".//polyline[@class='program-past-line']")), 3)
        self.assertEqual(len(tip.findall(".//polyline[@class='program-live-line']")), 2)
        self.assertEqual(len(tip.findall(".//rect[@class='program-crate']")), 1)
        # Compile takes its least width, 64 px. The tests run for 6 s of the 60 s in the Test part.
        now = tip.find(".//line[@class='program-current-time']")
        assert now is not None
        self.assertAlmostEqual(float(now.get("x1", "")), 27 + 64 + (344 - 5 - 27 - 64) * 6 / 60)
        self.assertFalse(tip.findall(".//dl"))
        # bob, 11-30 (List 913): a row with no memory sample shows its state, never unavailable.
        tip = self.program_memory_tip(program_memory_fixture(started=True),
                                      used={"kind": "RunUseUnavailable", "reason": "memory.stat is missing"})
        self.assertEqual(tip.findtext("./dd[@class='title']"), "running 10s")
        self.assertNotIn("unavailable", "".join(tip.itertext()))

    def test_program_memory_now_label_stays_off_the_axis_at_the_start_of_a_run(self) -> None:
        memory = program_memory_fixture(started=False)
        memory["live"]["compile"].update(duration_ms=100, segments=(((100, GIB),),), peak=(100, GIB))
        tip = self.program_memory_tip(memory)
        now = tip.find(".//text[@class='program-current-label']")
        name = tip.find(".//text[@class='program-phase-name']")
        assert now is not None and name is not None
        self.assertEqual((now.get("x"), name.text, name.get("x")), ("39", "Compile", "55"))

    def test_program_memory_test_before_start_uses_the_past_reserve(self) -> None:
        tip = self.program_memory_tip(program_memory_fixture(started=False))
        self.assertEqual(self.program_memory_table(tip)[1:], [["Reserved", "5.0 GiB", "4.0 GiB"], ["Elapsed", "8s", "—"],
                                                              ["Now", "4.0 GiB", "not started"]])
        start, split, step, end = self.reserve_points(tip)
        axis = tip.find(".//line[@class='program-axis']")
        assert axis is not None
        self.assertEqual((start[0], end[0]), (float(axis.get("x1", "")), float(axis.get("x2", ""))))
        self.assertEqual((split[0], step[1]), (step[0], end[1]))
        self.assertLess(split[1], step[1])

    def test_program_memory_shows_live_compile_without_a_past_run(self) -> None:
        tip = self.program_memory_tip(program_memory_fixture(started=False, with_past=False))
        self.assertEqual(self.program_memory_key(tip), ["This run (live)", "Past run · none recorded", "Reserved"])
        self.assertIsNotNone(tip.find(".//polyline[@class='program-live-line']"))
        self.assertIsNone(tip.find(".//polyline[@class='program-past-line']"))
        self.assertEqual(len(self.reserve_points(tip)), 2)

    def test_program_memory_of_a_step_without_tests_has_only_the_compile_part(self) -> None:
        memory = program_memory_fixture(started=False)
        assert memory["past"] is not None
        memory["live"]["test"] = memory["past"]["test"] = memory["test_reserve"] = None
        tip = self.program_memory_tip(memory)
        self.assertEqual(self.program_memory_table(tip), [["", "Compile"], ["Reserved", "5.0 GiB"], ["Elapsed", "8s"],
                                                          ["Now", "4.0 GiB"]])
        self.assertNotIn("Test", list(tip.itertext()))
        axis = tip.find(".//line[@class='program-axis']")
        assert axis is not None
        self.assertEqual([x for x, _ in self.reserve_points(tip)], [float(axis.get("x1", "")), float(axis.get("x2", ""))])

    def test_program_memory_of_an_ended_trace_has_no_value_now(self) -> None:
        memory = program_memory_fixture(started=False)
        memory["live"]["compile"]["state"] = "stopped"
        tip = self.program_memory_tip(memory)
        self.assertEqual(self.program_memory_table(tip)[-1], ["Now", "—", "not started"])
        self.assertIsNone(tip.find(".//line[@class='program-current-time']"))

    def test_program_memory_gives_the_total_time_of_two_hana_crate_parts(self) -> None:
        memory = program_memory_fixture(started=True)
        assert memory["past"] is not None
        memory["past"].update(hana_crate_bands=((1000, 4000), (8000, 12000)), hana_compile_ms=7000)
        caliper = self.program_memory_tip(memory).find(".//g[@class='program-caliper']")
        assert caliper is not None
        self.assertEqual([text.text for text in caliper.findall("text")],
                         ["3s", "4s", "Peak run hana crate compile · 7s total"])

    def test_program_memory_with_a_label_above_the_plot_keeps_its_height(self) -> None:
        memory = program_memory_fixture(started=True)
        assert memory["past"] is not None
        # The live line covers the whole plot height, so its peak label finds no free place.
        points = tuple((index * 40, (index % 2) * 7 * GIB) for index in range(201))
        memory["live"]["compile"].update(segments=(points,), peak=points[101])
        tip = self.program_memory_tip(memory)
        chart, = tip.findall("./dd/section/svg")
        self.assertEqual(chart.get("viewBox"), "0 0 344 185")

    def test_program_memory_without_data_has_an_empty_chart_of_the_final_height(self) -> None:
        for failed, words in (("false", ""), ("true", "Chart not available.")):
            with self.subTest(failed=failed):
                tip = ElementTree.fromstring(str(self.page_expression(
                    f"(programChart = {{path:data.walk[0].program_memory, memory:null, failed:{failed}}}, "
                    + "buildsTooltipHtml('row:hana', data))",
                    {"read_at": 400, "zone": "Asia/Ho_Chi_Minh", "walk": [program_memory_row()]}, walk=True)))
                chart, = tip.findall("./dd/section[@class='program-phase empty']/svg")
                self.assertEqual(self.chart_size(chart), ("344", "185"))
                self.assertEqual("".join(chart.itertext()).strip(), words)
                self.assertEqual(self.program_memory_key(tip), ["This run (live)"])
                self.assertEqual([row[0] for row in self.program_memory_table(tip)], ["", "Reserved", "Elapsed", "Now"])

    def test_the_page_reads_a_chart_file_only_for_the_open_tooltip(self) -> None:
        source = Path(memory_feed.__file__).with_name("memory_live.html").read_text()
        state = source[source.index("let programChart = null;"):source.index("const tip =")]
        reader = source[source.index("async function readProgramMemory("):source.index('document.getElementById("pill").addEventListener("click", hideTip)')]
        javascript = """
const requests = [], shown = [], steps = [];
let latest = {walk:{'row:a':{program_memory:'a.json'}, 'row:b':{program_memory:'b.json'}, 'row:plain':{}}};
let paused = false, open;
const stepRow = (key, data) => data.walk[key];
const pageTooltipHtml = () => '<dl></dl>';
const programMemoryHtml = memory => memory.name, programEmptyHtml = failed => failed ? 'not available' : 'empty';
const SECONDS = 3, limits = [];
const AbortSignal = {timeout:ms => { const limit = new AbortController(); limits.push(ms);
  return Object.assign(limit.signal, {expire:() => limit.abort()}); }};
const fetch = (path, {signal}) => new Promise((resolve, reject) => {
  signal.addEventListener('abort', () => reject(signal.reason));
  requests.push({path, reject, expire:signal.expire,
    reply:name => resolve({ok:true, json:async () => ({name})}), refuse:() => resolve({ok:false, status:404})});
});
const tips = {key:() => open, refresh:html => shown.push(html.slice(4, -5))};
const settle = () => new Promise(resolve => setImmediate(resolve));
const show = key => { openProgramChart(key); open = key; };
const reading = () => { void refreshProgramChart(); };
const record = async name => { await settle(); steps.push([name, requests.length, currentBuildsTooltip(open ?? 'row:plain').slice(4, -5), shown.length]); };
""" + state + reader + """
(async () => {
  reading();
  await record('no open tooltip');
  show('row:plain'); reading();
  await record('row without a chart');
  show('row:a'); reading();
  await record('one request at a time');
  requests[0].reply('a1');
  await record('first data');
  reading(); open = undefined; requests[1].reply('late');
  await record('late reply of a closed tooltip');
  show('row:a'); open = undefined; show('row:a'); requests[2].reply('late');
  await record('late reply of an earlier opening');
  requests[3].reply('a2');
  await record('reply of this opening');
  reading(); requests[4].refuse();
  await record('failed read keeps the chart');
  reading(); show('row:b'); requests[5].reply('late');
  await record('late reply of another row');
  requests[6].reject(new Error('offline'));
  await record('failed first read');
  reading(); requests[7].reply('b1');
  await record('next reading tries again');
  reading(); paused = true; requests[8].reply('b2'); await settle(); reading();
  await record('paused page keeps the chart');
  paused = false; reading(); await settle(); reading();
  await record('request without a reply');
  requests[9].expire();
  await record('the time limit ends the request');
  reading(); requests[10].reply('b3');
  await record('next reading after the time limit');
  open = undefined; latest.walk['row:b'] = {}; show('row:b');
  latest.walk['row:b'] = {program_memory:'b.json'}; reading();
  await record('chart file that comes back after the opening');
  steps.push(['time limits', ...new Set(limits)]);
  process.stdout.write(JSON.stringify(steps));
})();
"""
        result = subprocess.run([test_memory_feed.node_executable(), "-e", javascript], text=True, capture_output=True,
            timeout=test_hang_guard.TEST_HANG_GUARD_SECS, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout), [
            ["no open tooltip", 0, "", 0],
            ["row without a chart", 0, "", 0],
            ["one request at a time", 1, "empty", 0],
            ["first data", 1, "a1", 1],
            ["late reply of a closed tooltip", 2, "", 1],
            ["late reply of an earlier opening", 4, "a1", 1],
            ["reply of this opening", 4, "a2", 2],
            ["failed read keeps the chart", 5, "a2", 3],
            ["late reply of another row", 7, "empty", 3],
            ["failed first read", 7, "not available", 4],
            ["next reading tries again", 8, "b1", 5],
            ["paused page keeps the chart", 9, "b1", 5],
            ["request without a reply", 10, "b1", 5],
            ["the time limit ends the request", 10, "b1", 6],
            ["next reading after the time limit", 11, "b3", 7],
            ["chart file that comes back after the opening", 12, "empty", 7],
            ["time limits", 3000],
        ])

    def test_open_program_memory_tooltip_updates_with_the_next_reading(self) -> None:
        path = "program_memory/next.json"
        before, after = program_memory_row(), {**program_memory_row(), "program_memory": path}
        charts = {PROGRAM_MEMORY_PATH: program_memory_fixture(started=False), path: program_memory_fixture(started=True)}
        source = Path(memory_feed.__file__).with_name("memory_live.html").read_text()
        restore = source[source.index("function restoreReportView("):source.index("function render(d)")]
        expression = """(() => {
          globalThis.latest = data;
          const setChart = path => { programChart = {path, memory:data.charts[path]}; };
          setChart(data.walk[0].program_memory);
          globalThis.window = {innerWidth: 1600, innerHeight: 720, addEventListener() {}};
          globalThis.document = {documentElement: {clientWidth: 1600, clientHeight: 720},
            addEventListener() {}, querySelector: () => null};
          const tip = {
            classList: {add() {}, remove() {}, toggle() {}}, style: {setProperty() {}}, offsetWidth: 368,
            get offsetHeight() { return this.innerHTML.includes('not started') ? 180 : 614; },
            querySelector() { return null; },
            getBoundingClientRect() { return {width: this.offsetWidth, height: this.offsetHeight}; },
          };
          const bounds = () => {
            const top = parseFloat(tip.style.top);
            return [top, top + tip.offsetHeight];
          };
          const tips = hoverTips(tip, currentBuildsTooltip);
          const hideTip = tips.hide;
          tips.show('row:hana', 600, 350);
          const before = tip.innerHTML;
          const initialBounds = bounds();
          latest = { ...data, walk: [data.next] };
          setChart(data.next.program_memory);
        """ + restore + """
          restoreReportView({details: []});
          const refreshed = tip.innerHTML;
          const refreshedBounds = bounds();
          const key = tips.key();
          hideTip();
          tips.show('row:hana', 600, 350);
          return [before, refreshed, key, [initialBounds, refreshedBounds, bounds()]];
        })()"""
        opened, refreshed, key, positions = cast(tuple[str, str, str, list[tuple[int, int]]], self.page_expression(
            expression, {"read_at": 400, "walk": [before], "next": after, "charts": charts}, walk=True))
        self.assertIn("not started", opened)
        self.assertNotIn("not started", refreshed)
        self.assertEqual(len(ElementTree.fromstring(refreshed).findall(".//polyline[@class='program-live-line']")), 2)
        self.assertEqual(key, "row:hana")
        for stage, (top, bottom) in zip(("initial", "refreshed", "reopened"), positions, strict=True):
            with self.subTest(stage=stage):
                self.assertGreaterEqual(top, 8)
                self.assertLessEqual(bottom, 712)

    def test_a_queued_run_hover_says_its_use_need_room_and_progress(self) -> None:
        row = memory_tests.ProgressKeepAsideTests.reservation("gate", need=4 * GIB)
        memory = admission_records.MeasuredMemory(9 * GIB, anonymous=admission_records.AnonymousRunUse(GIB))
        adjusted = gate.progress_memory(row, memory, gate.AttributedStepUse(memory.anonymous, True),
            progress.ProgressCounter("suites:1", 8, 10), memory_tests.ProgressKeepAsideTests.profile("suites:1", 3 * GIB // 2),
            admission_policy_fixture())
        inputs = memory_tests.ProgressKeepAsideTests.inputs((row,), (adjusted,))
        room = gate.inputs_room(inputs, admission_policy_fixture())
        assert isinstance(room, admission_records.MemoryRoom)
        self.assertTrue(memory_feed.need_in_next_part(inputs.running))
        self.assertFalse(memory_feed.need_in_next_part(()))
        module_counter = memory_feed.row_progress(inputs.running, progress.TOKEN_WAIT_REASON)
        assert module_counter["kind"] == "RowProgress"
        test_counter: memory_feed.RowProgress = {**module_counter, "unit": "tests"}
        hold = room.runs[0]
        for name, counter, ordering_note in (
            ("gate", module_counter, True),
            ("test affected", module_counter, True),
            ("fixture-project test affected", module_counter, True),
            ("gate", test_counter, False),
        ):
            with self.subTest(name=name, unit=counter["unit"]):
                hover = cast(list[str], self.page_expression("tipText('row:fixture-run-0', data)", {"read_at": 400, "walk": [{
                    "name": name, "unit": "fixture", "showrunner": "fixture-production", "started_at": 100,
                    "title": {"unit": "fixture", "step": name},
                    "used": 1, "reserved": 0.5, "counted": 1.5, "queued": True, "keep_text": "",
                    "need": memory_feed.gib(hold.memory.need), "need_part": True, "progress": counter}]}))
                self.assertEqual(hover[0], f"fixture · {name}  running 5m")
                lines = ["Showrunner  fixture-production", "Tokens  —", "Runs on  natedev",
                         f"Testing  8 of 10 {counter['unit']} · 80.0%"]
                if ordering_note:
                    lines.append("Order  slowest first")
                self.assertEqual(hover[1], "\n".join(lines))
        for row, expected in (({"between_steps": True, "used": 1, "reserved": 2}, "between steps"),
                              ({"used": {"kind": "RunUseUnavailable", "reason": "private memory.stat is missing"}, "reserved": 2}, "running"),
                              ({"between_steps": True, "used": 1, "reserved": 2, "started_at": 0}, "between steps"),
                              ({"used": 1, "reserved": 0, "started_at": 100}, "running 5m")):
            with self.subTest(row=row):
                run_data = {"read_at": 400, "walk": [{
                    "name": "gate", "unit": "fixture", "queued": True, "keep_text": "", "counted": 1,
                    "need": 4.0, "need_part": False, **row}]}
                hover = cast(list[str], self.page_expression("tipText('row:fixture-run-0', data)", run_data))
                self.assertTrue(hover[0].endswith(f"  {expected}"), hover[0])
                if "used" in row and isinstance(row["used"], dict):
                    # List 913: no unavailable words, in the title or in the lines.
                    self.assertEqual(hover[1], "Tokens  —")
                    self.assertNotIn("unavailable", hover[0])
                else:
                    # List 1086: the row memory bar shows the use and the reserve; the tooltip does not repeat them.
                    self.assertNotIn("Uses", hover[1])
                    self.assertNotIn("Build reserved", hover[1])
                    used, reserve = cast(list[str], self.page_expression(BAR_AMOUNTS, run_data))
                    self.assertEqual(used, "1.0 GiB")
                    self.assertEqual(reserve, f"{row['reserved']:.1f} GiB")

    def test_every_running_and_queued_hover_starts_with_who_ran_it(self) -> None:
        for runner, extra, expected in (
            ("showrunner", {"unit": "—"}, [("Showrunner", "builds")]),
            ("unit director", {}, [("Showrunner", "builds")]),
            ("worker", {"worker": "impl2"}, [("Showrunner", "builds"), ("Worker", "impl2")]),
            ("worker", {"unit": "—", "worker": "staff1"}, [("Showrunner", "builds"), ("Worker", "staff1")]),
            ("unknown", {"showrunner": "owner not recorded", "unit": "owner not recorded"}, [])):
            row = {"name": "hana nextest", "queued": True, "used": 1, "reserved": 0, "counted": 1,
                   "showrunner": "builds", "unit": "report", "runner": runner, **extra}
            data = {"read_at": 200, "walk": [row, {**row, "kind": "mac-build", "started_at": 100, "read_at": 190}],
                    "waiters": [{**row, "need": 2, "since": 100, "why": "its turn"}]}
            for key in ("row:fixture-run-0", "row:fixture-run-1", "wait:fixture-wait-0"):
                with self.subTest(runner=runner, key=key):
                    html = cast(str, self.page_expression(f"tooltipHtml('{key}', data)", data, walk=True))
                    grid = ElementTree.fromstring(html)
                    self.assertEqual((grid.tag, grid.get("class")), ("dl", "tip"))
                    fields = [(cell.text, grid[index+1].text) for index, cell in enumerate(grid) if cell.tag == "dt"]
                    self.assertEqual(fields[1:1+len(expected)], expected)
                    self.assertNotIn("Unit", [pair[0] for pair in fields])
                    self.assertNotIn("not recorded", html)

    def test_a_gate_hover_says_what_the_job_changes_below_its_title(self) -> None:
        about = "Merges the checkpoint into the sdlc branch, runs every test module, then pushes sdlc"
        row = {"name": "natemerge integrate", "queued": True, "used": 1, "reserved": 0, "counted": 1,
               "showrunner": "builds", "unit": "natemerge", "runner": "unit director",
               "title": {"unit": "natemerge", "step": "integrate"},
               "about": about, "changes": "sdlc branch"}
        data = {"read_at": 200, "walk": [row], "waiters": [{**row, "need": 2, "since": 100, "why": "its turn"}]}
        for key in ("row:fixture-run-0", "wait:fixture-wait-0"):
            with self.subTest(key=key):
                html = cast(str, self.page_expression(f"tooltipHtml('{key}', data)", data, walk=True))
                grid = ElementTree.fromstring(html)
                self.assertTrue((grid[0].text or "").startswith("natemerge · integrate"))
                self.assertNotIn(about, html)
                fields = [(cell.text, grid[index+1].text) for index, cell in enumerate(grid) if cell.tag == "dt"]
                self.assertEqual(fields[1:3], [("Changes", "sdlc branch"), ("Showrunner", "builds")])

    def test_a_test_only_gate_hover_shows_no_work_and_no_changes_line(self) -> None:
        # nate, 12-01 (List 898): a run that only tests shows no Changes line; a merge shows its branch.
        row = {"name": "test all", "queued": True, "used": 1, "reserved": 0, "counted": 1,
               "unit": "owner not recorded", "about": "Runs every test module", "changes": ""}
        data = {"read_at": 200, "walk": [row], "waiters": [{**row, "need": 2, "since": 100, "why": "its turn"}]}
        for key in ("row:fixture-run-0", "wait:fixture-wait-0"):
            with self.subTest(key=key):
                html = str(self.page_expression(f"tooltipHtml('{key}', data)", data, walk=True))
                grid = ElementTree.fromstring(html)
                # nate, List 557: "take the word "Work" line out completely at the top".
                self.assertNotIn("<dt>Work</dt>", html)
                self.assertNotIn("Runs every test module", html)
                self.assertNotIn("<dt>Changes</dt>", html)
                self.assertNotIn("no branch", html)
                self.assertIsNone(grid.find(".//dd[@class='caption']"))

    def test_fixed_final_route_names_natedev_and_its_reason_in_the_tooltip(self) -> None:
        from datetime import UTC
        from scripts.build_queue import execution_identity, placement, target_availability
        from scripts.build_targets import target_config
        from scripts.mac_test import claim_state
        from scripts.build_hold.owning_session import NoOwningSession

        mac = placement.PlacementDestination("mac", "mac", "fixture-mac", claim_state.WHOLE_MAC)
        local = placement.PlacementDestination("local", "natedev", "fixture-local", claim_state.WHOLE_MAC)
        constraints = placement.PlacementConstraints(execution_identity.SourceKeyKnown("source"), ("cargo", "check"),
            "/fixture", "", NoOwningSession(), (placement.PlacementCandidate(mac,
                placement.FixedExclusion("full gate runs on natedev")), placement.PlacementCandidate(local)))
        route = placement.constrained_step_route(target_config.ANY_ELIGIBLE_TARGET, constraints)
        shown = memory_feed.step_runs_on(route, target_availability.MacRoutes((), {}, UTC), "check", "/fixture", "")
        data = {"read_at": 200, "waiters": [{"name": "cargo-liner check", "since": 100, "need": 5,
            "runs_on": shown.text(), "because": shown.reason}]}
        hover = str(self.page_expression("tipText('wait:fixture-wait-0', data)", data))
        self.assertIn("Runs on  natedev", hover)
        self.assertIn("full gate runs on natedev", hover)
        self.assertNotIn("natedev or mac", hover)

    def test_running_folder_follows_runs_on_and_marks_breaks_at_slashes(self) -> None:
        path = "/home/fixture/build/long-repository-name/long-unit-name/8"
        run = {"name": "fixture: nextest", "machine": "natedev", "queued": True,
               "started_at": 100, "used": 1, "reserved": 0}
        walk: list[dict[str, object]] = [
            {**run, "run_folder": {"kind": "RecordedRunFolder", "path": path, "home": "/home/fixture"}},
            {**run, "between_steps": True, "run_folder": {"kind": "RunFolderNotReported"}},
            {**run, "name": "hana CI", "ci": True, "queued": False},
        ]
        data = {"read_at": 200, "walk": walk}
        rendered = cast(list[str], self.page_expression(
            "data.walk.map(row => tooltipHtml('row:' + row.key, data))", data, walk=True))
        recorded, pending, ci = map(ElementTree.fromstring, rendered)
        for tip, expected in ((recorded, "~/build/long-repository-name/long-unit-name/8"),
                              (pending, "not reported yet")):
            fields = list(tip)
            machine = next(index for index, cell in enumerate(fields) if cell.text == "Runs on")
            self.assertEqual(fields[machine + 2].text, "Folder")
            self.assertEqual("".join(fields[machine + 3].itertext()), expected)
        value = recorded.find("dd[@class='folder']")
        assert value is not None
        self.assertEqual([mark.tag for mark in value], ["span", "wbr"] * 4 + ["span"])
        self.assertEqual([mark.text for mark in value.findall("span")],
                         ["~/", "build/", "long-repository-name/", "long-unit-name/", "8"])
        self.assertNotIn("Folder", [cell.text for cell in ci.findall("dt")])
        chrome = shutil.which("google-chrome")
        if chrome is None:
            self.skipTest("Chrome is required for the folder layout check.")
        with self.subTest(layout="refresh at the right edge"):
            fixture = test_memory_feed.MemoryFeedTests()
            self.addCleanup(fixture.doCleanups)
            fixture.setUp()
            page_reading = fixture.guest_gate_page()
            guest = cast(memory_feed.RunRow, next(row for row in page_reading["walk"] if row.get("guest_run")))
            home = "/home/gate-runner"
            path = f"{home}/build/numbered-copy-{'m' * 46}/unit/8"
            guest["run_folder"] = memory_feed.RecordedRunFolder(path, home)
            with tempfile.TemporaryDirectory(prefix="folder-refresh-") as folder:
                memory_feed.publish_page(replace(memory_feed.read_configuration(), output_folder=Path(folder)))
                page = Path(folder) / PAGE_NAME
                browser_test = """
<output id="result"></output>
<script>
const confirmed = __READING__;
const guest = confirmed.walk.find(row => row.guest_run);
const pending = {...guest, guest_run: undefined, guest_unconfirmed: true, state: "uncertain",
                 run_folder: {kind: "RunFolderNotReported"}};
const key = 'row:' + guest.key;
render({...confirmed, walk: [pending]});
const row = document.querySelector('.walk-table tr[data-tip="' + key + '"]');
row.scrollIntoView({block: "center"});
const bounds = row.getBoundingClientRect();
// clientWidth is the visible width; innerWidth also counts the scrollbar.
const {clientWidth} = document.documentElement;
const x = Math.min(bounds.right - 1, clientWidth - 8);
row.dispatchEvent(new PointerEvent('pointermove', {
  bubbles: true, pointerType: 'mouse', clientX: x, clientY: (bounds.top + bounds.bottom) / 2,
}));
const value = () => [...tip.querySelectorAll('dt')].find(label => label.textContent === 'Folder')
  ?.nextElementSibling.textContent;
const before = value();
render({...confirmed, walk: [guest]});
const card = tip.firstElementChild.getBoundingClientRect();
document.querySelector('#result').textContent = JSON.stringify({
  // A card centered on the pointer would cross the right edge, so the page must move it left.
  before, after: value(), nearRight: x + card.width / 2 > clientWidth - 8, open: tip.classList.contains('on'),
  card: [card.left, card.top, card.right, card.bottom], viewport: [clientWidth, innerHeight],
});
</script>
"""
                _ = page.write_text(page.read_text().replace("</body>", browser_test.replace(
                    "__READING__", memory_feed.page_json(page_reading)) + "</body>"))
                result = chrome_page_dom(chrome, page.as_uri(), (1440, 900))
                self.assertEqual(result.returncode, 0, result.stderr)
                output = result.stdout.partition('<output id="result">')[2].partition("</output>")[0]
                layout = cast(dict[str, object], json.loads(output))
                left, top, right, bottom = cast(list[float], layout.pop("card"))
                width, height = cast(list[int], layout.pop("viewport"))
                self.assertEqual(layout, {"before": "not reported yet", "after": "~" + path[len(home):],
                    "nearRight": True, "open": True})
                self.assertTrue(0 <= left < right <= width and 0 <= top < bottom <= height,
                                (left, top, right, bottom, width, height))

    def test_a_ci_hover_keeps_its_ci_line(self) -> None:
        data = {"read_at": 200, "walk": [{"name": "hana CI", "ci": True, "ci_label": "hana CI · runner-1",
                "detail": "busy", "unit": "", "keep_text": "", "runner": "unknown"}]}
        hover = cast(list[str], self.page_expression("tipText('row:fixture-run-0', data)", data))
        self.assertEqual(hover[0], "hana CI · runner-1  running")
        self.assertEqual(hover[1], "Detail  busy\nRuns on  natedev")

    def test_a_running_row_hover_ends_the_memory_text_before_the_source_sentence(self) -> None:
        for keep_text, queued in (("need 11.3 GiB\nfull need: no matching anonymous profile", True),
                                  ("Memory the compiler cache holds. The queue does not start it.", False),
                                  ("Memory these processes hold. The queue did not start them.", False), ("", False)):
            with self.subTest(keep_text=keep_text, queued=queued):
                hover = cast(list[str], self.page_expression("tipText('row:fixture-run-0', data)", {"read_at": 400, "walk": [{
                    "name": "fixture nextest", "unit": "fixture", "showrunner": "fixture-production", "used": 1,
                    "reserved": 0, "counted": 1, "queued": queued, "keep_text": keep_text, "started_at": 100}]}))
                # nate, 12-01 (List 1086): Uses is on the row memory bar, not in the tooltip.
                lines = ["Showrunner  fixture-production", "Tokens  —", "Runs on  natedev"] if queued else [
                    "Showrunner  fixture-production", "Runs on  natedev", "Started by  not the queue"]
                self.assertEqual(hover[1], "\n".join(lines))

    def test_a_running_row_on_aws_shows_its_region_below_runs_on(self) -> None:
        # nate, Nov 29 about 00:00 EST: "i want to see the aws region it is running in the tooltip".
        run = {"name": "fixture nextest", "unit": "fixture", "showrunner": "fixture-production", "used": 1,
               "reserved": 0, "counted": 1, "queued": True, "keep_text": "", "started_at": 100}
        for machine, region, expected in (("claude-aws", "eu-south-2", "Runs on  claude-aws\nAWS region  eu-south-2\n"),
                                          ("natedev", "", "Runs on  natedev\n")):
            with self.subTest(machine=machine):
                row = {**run, "machine": machine, **({"aws_region": region} if region else {})}
                hover = cast(list[str], self.page_expression(
                    "tipText('row:fixture-run-0', data)", {"read_at": 400, "walk": [row]}))
                self.assertEqual(hover[1], "Showrunner  fixture-production\nTokens  —\n" + expected.removesuffix("\n"))

    def test_a_running_gpu_row_shows_its_download_below_the_spot_price(self) -> None:
        run = {"name": "fixture nextest", "unit": "fixture", "used": 1, "reserved": 0, "counted": 1, "queued": True,
               "keep_text": "", "started_at": 100, "machine": "hana-gpu", "aws_region": "eu-south-2"}
        place = "Tokens  —\nRuns on  hana-gpu\nAWS region  eu-south-2"
        for download, expected in (({"size_bytes": 10_415_295_693, "usd": "0.20830591386"}, "\nDownload  9.7 GiB · $0.21"),
                                   ({"size_bytes": 10_415_295_693, "usd": "0"}, "\nDownload  9.7 GiB · $0.00"),
                                   (None, "")):
            with self.subTest(download=download):
                row = {**run, **({"download": download} if download else {})}
                hover = cast(list[str], self.page_expression(
                    "tipText('row:fixture-run-0', data)", {"read_at": 400, "walk": [row]}))
                self.assertEqual(hover[1], place + expected)

    def test_running_trial_row_and_hover_show_the_wait_and_its_details(self) -> None:
        run: dict[str, object] = {"name": "fixture nextest", "unit": "fixture", "queued": True,
            "reserved": 0, "counted": 0, "started_at": 100, "machine": "hana-gpu", "assignment_target": "hana-gpu"}
        holder_file = "a" * 64 + ".holder"
        lock_details = (("text", "eu-south-2"), ("text", "shared-input"),
                        ("path", "/state/trial/input-wait.json"), ("path", f"/state/input-locks/{holder_file}"))
        capacity_details = (("path", "/state/trial/capacity-round-3.json"),)
        capacity_text = "GPU capacity round 3: no eligible offer"
        for text, hover, measured, details in (
            ("waits for trial holder-trial (upload since 14:02)", "trial holder-trial (upload since 14:02)", False, lock_details),
            ("waits for an unknown holder", "an unknown holder", False, lock_details),
            (capacity_text, capacity_text, True, capacity_details),
        ):
            with self.subTest(text=text):
                row = {**run, "used": 1 if measured else {"kind": "RemoteMemoryUnavailable"},
                       "trial_wait": {"text": text, "hover_text": hover,
                                      "details": [{"kind": kind, "text": value} for kind, value in details]}}
                data = {"total": 64, "cap": 48, "taken": 4, "read_at": 200, "waiters": [], "walk": [row]}
                table, tip_html = cast(tuple[str, str], self.page_expression(
                    "(renderWalk(data), [$('walk').innerHTML, tooltipHtml('row:fixture-run-0', data)])", data, walk=True))
                self.assertIn(text, table)
                for _, value in details:
                    self.assertNotIn(value, table)
                fields = list(ElementTree.fromstring(tip_html))
                labels = [field.text for field in fields if field.tag == "dt"]
                with self.subTest(field="Waits for"):
                    self.assertEqual(labels.count("Waits for"), 1)
                    index = next(i for i, field in enumerate(fields) if field.tag == "dt" and field.text == "Waits for")
                    self.assertEqual(fields[index + 1].text or fields[index + 2].text, hover)
                with self.subTest(field="Details"):
                    index = next(i for i, field in enumerate(fields) if field.tag == "dt" and field.text == "Details")
                    values = fields[index + 2:index + 2 + len(details)]
                    self.assertEqual(["".join(value.itertext()) for value in values], [value for _, value in details])
                    for value, (kind, detail) in zip(values, details, strict=True):
                        self.assertEqual(value.tag, "dd")
                        if kind == "path":
                            segments = value.findall("span")
                            self.assertEqual(segments[-1].text, Path(detail).name)
                            self.assertEqual([mark.tag for mark in value], ["span", "wbr"] * detail.count("/") + ["span"])
                            self.assertTrue(all((mark.text or "").endswith("/") for mark in segments[:-1]))

    def test_the_running_trial_wait_leaves_space_for_the_missing_memory_label(self) -> None:
        chrome = shutil.which("google-chrome")
        if chrome is None:
            self.skipTest("Chrome is required for the trial wait layout check.")
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        text = "waits for trial holder-trial (upload since 14:02)"
        script = """
const reading = __READING__;
const guest = reading.walk.find(row => row.guest_run);
const run = {...guest, key:'trial-wait', guest_run:undefined, machine:'hana-gpu', assignment_target:'hana-gpu',
  title:{unit:'fixture', step:'nextest'}, progress:undefined, used:{kind:'RemoteMemoryUnavailable'},
  trial_wait:{text:__WAIT__, hover_text:'trial holder-trial (upload since 14:02)', details:[]}};
render({...reading, walk:[run], waiters:[], held_places:[]});
const row = document.querySelector('[data-run="trial-wait"]');
const note = row.querySelector('.wait-note');
const amounts = row.querySelector('.amounts');
const range = document.createRange();
range.selectNodeContents(amounts);
const memory = range.getBoundingClientRect();
const wait = note.getBoundingClientRect();
document.querySelector('#result').textContent = JSON.stringify({
  wait:note.textContent, memory:amounts.textContent,
  overlap: wait.left < memory.right && memory.left < wait.right && wait.top < memory.bottom && memory.top < wait.bottom,
  fits: note.scrollWidth <= note.clientWidth,
});
""".replace("__READING__", memory_feed.page_json(fixture.guest_gate_page())).replace("__WAIT__", json.dumps(text))
        with tempfile.TemporaryDirectory(prefix="trial-wait-layout-") as folder:
            page = Path(folder) / PAGE_NAME
            document = memory_feed.page_document(0).replace("</body>",
                '<output id="result"></output><script>' + script + '</script></body>')
            _ = page.write_text(document, encoding="utf-8")
            result = chrome_page_dom(chrome, page.as_uri(), (1440, 900))
        self.assertEqual(result.returncode, 0, result.stderr)
        output = result.stdout.partition('<output id="result">')[2].partition("</output>")[0]
        self.assertEqual(json.loads(output), {"wait": text, "memory": "no memory reading", "overlap": False, "fits": True})

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the hover width check.")
    def test_a_long_title_ends_in_an_ellipsis_and_cuts_no_value(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        expression = """(() => {
  const reading = __READING__;
  const run = {key:'long-title', name:'long title', unit:'cargo-liner-style',
    showrunner:'cargo-liner', caller:'cargo-liner-style', detail:'step 5 of 5', about:'Holds memory between build steps',
    title:__TITLE__, between_steps:true, started_at:0, queued:true, keep_text:'',
    used:0, reserved:4.5, counted:4.5, run_folder:{kind:'RunFolderNotReported'}};
  render({...reading, walk:[run], waiters:[], held_places:[]});
  showTip('row:long-title', innerWidth / 2, 420);
  const card = document.querySelector('#tip > .tip'), box = card.getBoundingClientRect();
  const edge = box.right - parseFloat(getComputedStyle(card).paddingRight);
  const title = card.querySelector('dt.title'), style = getComputedStyle(title);
  return {width:box.width, inside:box.left >= 0 && box.right <= innerWidth, status:card.querySelector('dd.title').textContent,
    cut:[...card.querySelectorAll('dd')].filter(cell => cell.getBoundingClientRect().right > edge + 1
      || cell.scrollWidth > cell.clientWidth + 1).map(cell => cell.textContent),
    oneLine:title.clientHeight < 2 * parseFloat(style.lineHeight), shortened:title.scrollHeight > title.clientHeight};
})()""".replace("__READING__", memory_feed.page_json(fixture.guest_gate_page()))
        browser = shared_chrome(self)
        with tempfile.TemporaryDirectory(prefix="long-title-") as folder:
            page = Path(folder) / PAGE_NAME
            _ = page.write_text(memory_feed.page_document(0), encoding="utf-8")
            for width, title in ((width, title) for width in (1440, 390) for title in (
                    {"unit": "cargo-liner-style", "step": "nextest cargo-mend"},
                    {"unit": "", "step": "one_unbroken_test_name_that_is_wider_than_the_tooltip"})):
                with self.subTest(width=width, title=title):
                    _ = browser.command("Emulation.setDeviceMetricsOverride",
                                        {"width": width, "height": 900, "deviceScaleFactor": 1, "mobile": False}, browser.session)
                    browser.navigate(page.as_uri())
                    reply = browser.command("Runtime.evaluate", {"expression": expression.replace("__TITLE__", json.dumps(title)),
                                                                 "returnByValue": True}, browser.session)
                    self.assertNotIn("exceptionDetails", reply, reply)
                    shown = cast(dict[str, object], cast(dict[str, object], reply["result"])["value"])
                    self.assertLessEqual(cast(float, shown.pop("width")), 376.5)
                    self.assertEqual(shown, {"inside": True, "status": "between steps", "cut": [], "oneLine": True,
                                             "shortened": True})

    def test_a_run_that_lost_machines_shows_the_time_on_each_machine_and_the_total(self) -> None:
        # The user, 11-30 (List 875): "we should show the runtime on each machine and the total".
        run = {"name": "fixture nextest", "unit": "fixture", "showrunner": "fixture-production", "used": 1,
               "reserved": 0, "counted": 1, "queued": True, "keep_text": "", "started_at": 100, "machine": "claude-aws"}
        lost = {"started_at": 100, "ended_at": 220, "ended_text": "13:02 EST", "aws_ended": True}
        failed = {"started_at": 220, "ended_at": 0, "ended_text": "", "aws_ended": False}
        current = {"started_at": 280, "ended_at": 0, "ended_text": "", "aws_ended": False}
        expression = """[tooltipRows('row:fixture-run-0', data).filter(row => /^Machine|^Waiting for|^Total$/.test(row.label)
          || row.kind === 'long').map(row => [row.label, row.value, row.kind]),
          [durationMinutes(2), durationMinutes(1), durationMinutes(5)]]"""
        def expected(lost_known: bool, forms: list[str]) -> list[list[str]]:
            two, one, five = forms[0], forms[1], forms[2]
            first = [f"{two}, ended by AWS at 13:02 EST" if lost_known else "time unknown, failed"]
            waiting = [["Waiting for machines", one, "field"]] if lost_known else []
            return [["Machine 1", *first, "machine-run"], ["Machine 2", f"{two}, running", "machine-run"], *waiting,
                    ["Total", five, "sum" if lost_known else "field"],
                    ["", "The run continued with the tests that had not passed", "long"]]

        for runs, lost_known in (([lost, current], True), ([failed, current], False)):
            with self.subTest(runs=runs):
                rows, forms = cast(tuple[list[list[str]], list[str]], self.page_expression(
                    expression, {"read_at": 400, "walk": [{**run, "machine_runs": runs}]}))
                self.assertEqual(rows, expected(lost_known, forms))
        hover = cast(list[str], self.page_expression("tipText('row:fixture-run-0', data)", {"read_at": 400, "walk": [run]}))
        self.assertNotIn("Machine 1", hover[1])
        self.assertNotIn("The run continued", hover[1])

    def test_cloud_hover_uses_the_table_stage_and_shows_location_and_progress(self) -> None:
        for stage, counter, expected in (
            ("testing", progress.ProgressCounter("modules", 852, 852), "Testing  852 of 852 modules"),
            ("uploading", progress.ProgressCounter("modules", 852, 852), "Uploading  852 of 852 modules"),
            ("launch", progress.NoCounter("no cloud counter"), "Stage  launch"),
            ("", progress.NoCounter("no cloud counter"), ""),
        ):
            with self.subTest(stage=stage):
                data = {"walk": [{"kind": "cloud", "machine": "aws", "name": "gate",
                    "unit": "cloud-unit", "showrunner": "fixture", "stage": stage, "location": "eu-south-2, zone b",
                    "progress": memory_feed.cloud_row_progress(counter)}]}
                shown = cast(list[str], self.page_expression(
                    "[stageText(data.walk[0]), ...tipText('row:fixture-run-0', data)]", data))
                place, _, tip = shown
                self.assertEqual(place, stage or "—")
                self.assertIn("Showrunner  fixture\nTokens  —\nRuns on  AWS\nWhere  eu-south-2, zone b", tip)
                self.assertNotIn("Status  ", tip)
                self.assertNotIn("Uses", tip)
                if expected:
                    self.assertIn(expected, tip)
                else:
                    self.assertNotIn("Stage  ", tip)
                if isinstance(counter, progress.ProgressCounter):
                    # List 1086: the stage line ends with the share done.
                    self.assertRegex(tip, r" · 100\.0%\nOrder  slowest first")

    def test_cloud_chart_shows_only_failures_and_the_late_update(self) -> None:
        for status, late_age, expected in (
            ("1 failed module", "3m", "1 failed module · no update for 3m"),
            ("", "3m", "no update for 3m"),
            ("", "", ""),
        ):
            with self.subTest(status=status, late_age=late_age):
                row = {"status": status, "stale": bool(late_age), "late_age": late_age}
                html = str(self.page_expression("cloudStatus(data.row, 'row:fixture-run-0')", {"row": row}, walk=True))
                chart = ElementTree.fromstring(html).find("./div[@class='amounts']")
                assert chart is not None
                self.assertEqual("".join(chart.itertext()), expected)

    def test_progress_percent_rounds_to_one_decimal_without_early_completion(self) -> None:
        for done, total, percent, expected in (
            (835, 836, 100 * 835 / 836, "99.9%"),
            (836, 836, 100, "100.0%"),
            (999, 1000, 100, "99.9%"),
            (0, 836, 0, "0.0%"),
        ):
            with self.subTest(done=done, total=total, percent=percent):
                text = self.page_expression("progressRows(data)", {"progress": {
                    "kind": "RowProgress", "phase": "building", "unit": "units",
                    "done": done, "total": total, "percent": percent}})
                self.assertIn(expected, str(text))
                self.assertIn(f"{done} of {total} units", str(text))

    def test_pressure_percent_rounds_to_one_decimal(self) -> None:
        hover = self.page_expression("[tipText('g-some', data), tipText('g-full', data), tipText('g-swap', data)]", {
            "psi": {"some": 1.29, "full": 0.09}, "limits": {"some": 25, "full": 5}})
        self.assertEqual(hover, [
            ["Some tasks stall  1.3%", "Memory waits of at least one task\nAverage over  10 s\nQueue holds above  25.0%"],
            ["All tasks stall  0.1%", "Memory waits of all active tasks\nAverage over  10 s\nQueue holds above  5.0%"],
            ["Swap used  3.0 GiB", "Memory held on disk\nCapacity  8.0 GiB"]])

    def test_pressure_level_uses_stalls_without_a_swap_limit(self) -> None:
        for some, full, used, pressure, expected in (
            (0, 0, 8, "none", "ok"),
            (15, 0, 0, "none", "warn"),
            (0, 3, 0, "none", "warn"),
            (26, 0, 0, "memory pressure: some avg10 26.0", "hold"),
        ):
            with self.subTest(some=some, full=full, swap_used=used):
                result = self.page_expression("level(data)", {
                    "psi": {"some": some, "full": full}, "limits": {"some": 25, "full": 5},
                    "pressure": pressure, "swap": {**SWAP_FIXTURE, "used_bytes": used * GIB}})
                self.assertEqual(result, expected)

    def test_step_table_uses_the_first_column_for_stage_and_waiting_place(self) -> None:
        for waiting in (False, True):
            with self.subTest(waiting=waiting):
                running: list[dict[str, object]] = [
                    {"name": "local build", "queued": True,
                     "progress": {"kind": "RowProgress", "phase": "building"}},
                    {"name": "gate", "queued": True,
                     "progress": {"kind": "RowProgress", "phase": "testing"}},
                    {"name": "Mac builds", "kind": "cloud", "machine": "mac",
                     "progress": {"kind": "NoProgress"}},
                    {"name": "cloud test", "kind": "cloud", "machine": "aws", "stage": "testing",
                     "progress": {"kind": "RowProgress"}},
                    {"name": "cloud setup", "kind": "cloud", "machine": "aws",
                     "progress": {"kind": "NoProgress"}},
                    {"name": "Mac test", "kind": "cloud", "machine": "mac", "stage": "testing",
                     "progress": {"kind": "RowProgress"}},
                    {"name": "hana CI", "ci_label": "hana CI", "queued": True,
                     "progress": {"kind": "NoProgress"}},
                    {"name": "CI counter", "ci_label": "hana CI", "queued": True,
                     "progress": {"kind": "RowProgress", "phase": "building"}},
                ]
                waiting_kinds: tuple[tuple[str, dict[str, object]], ...] = (
                    ("first", {}), ("cloud wait", {"kind": "cloud"}), ("second", {}))
                waiters = [{"name": name, "since": 100, "detail": "fixture", "pid": 20 + index,
                            "progress": {"kind": "RowProgress", "phase": "building"}, **extra}
                           for index, (name, extra) in enumerate(waiting_kinds)]
                data = {"total": 64, "cap": 48, "taken": 4, "read_at": 200,
                        "walk": running, "waiters": waiters if waiting else []}
                rendered = self.page_expression("(renderWalk(data), $('walk').innerHTML)", data, walk=True)
                root = ElementTree.fromstring(f"<root>{rendered}</root>")
                table = root.find(".//table")
                assert table is not None
                headers = [cell for cell in table.findall("./thead/tr/th") if cell.get("class") not in ("row-action", "kill")]
                self.assertEqual([header_name(cell) for cell in headers],
                                 ["Stage", "Done", "Dur", "Step", "Machine", "Region", "Machine", "Cost", "vCPU", "CPU"])
                self.assertEqual(table.findall(".//*[@class='stage']"), [])
                for index, expected in enumerate(("building", "testing", "—", "testing", "—", "testing", "—", "building")):
                    row = table.find(f"./tbody/tr[@data-tip='row:fixture-run-{index}']")
                    assert row is not None
                    self.assertEqual(row[0].get("class"), "place")
                    self.assertEqual(row[0].text, expected)
                    self.assertEqual([cell.get("class") for cell in row[-4:]],
                                     ["vcpus", "cpu", "row-action", "kill"])
                    self.assertIsNone(row.find("td[@class='moved']"))
                queue_headers = table.findall("./tbody/tr[@class='queue-head']")
                spacers = root.findall("./div[@class='walk-chart']/div[@class='walk-chart-head queue-head']")
                self.assertEqual(len(queue_headers), int(waiting))
                self.assertEqual(len(spacers), 1)
                if waiting:
                    columns = [cell for cell in queue_headers[0]
                               if cell.tag == "th" and cell.get("class") not in ("row-action", "kill")]
                    self.assertEqual([header_name(cell) for cell in columns],
                                     ["#", "Done", "Waiting", "Step", "Machine"])
                    self.assertEqual([cell.get("class") for cell in queue_headers[0][-2:]], ["row-action", "kill"])
                    self.assertTrue(all(cell.get("scope") == "col" for cell in queue_headers[0]))
                    for index, expected in enumerate(("1", "cloud", "2")):
                        row = table.find(f"./tbody/tr[@data-tip='wait:fixture-wait-{index}']")
                        assert row is not None
                        self.assertEqual(row[0].text, expected)
                        self.assertIsNone(row.find("td[@class='tokens']"))
                for row in table.findall("./tbody/tr"):
                    if "wait" in row.get("class", "").split() or row.get("class") == "queue-head":
                        self.assertEqual(len(row), len(queue_headers[0]))
                    self.assertEqual(sum(int(cell.get("colspan", "1")) for cell in row), len(headers) + 2)

    def test_kept_place_rows_are_dim_and_other_rows_are_not(self) -> None:
        chrome = shutil.which("google-chrome")
        if chrome is None:
            self.skipTest("Chrome is required for the kept place style check.")
        held = self.kept_place_row()
        reading = {"total": 64, "read_at": 200, "walk": [], "held_places": [held],
            "waiters": [{"name": "phases", "unit": "phases", "since": 40, "need": 2, "targets": held["targets"]},
                        {"name": "research", "since": 60, "need": 3}]}
        script = self.role_setup() + """
renderWalk(__READING__);
const opacity = selector => [...document.querySelectorAll('#walk ' + selector)].map(row => getComputedStyle(row).opacity);
document.querySelector('#result').textContent = JSON.stringify([
  opacity('.wrow.held'), opacity('tr.held'), opacity('.wrow.wait'), opacity('tr.wait')]);
""".replace("__READING__", json.dumps(reading))
        with tempfile.TemporaryDirectory(prefix="kept-place-dim-") as folder:
            page = Path(folder) / PAGE_NAME
            document = memory_feed.page_document(0).replace("</body>",
                '<output id="result"></output><script>' + script + '</script></body>')
            _ = page.write_text(document, encoding="utf-8")
            result = chrome_page_dom(chrome, page.as_uri(), (1440, 900))
        self.assertEqual(result.returncode, 0, result.stderr)
        output = result.stdout.partition('<output id="result">')[2].partition("</output>")[0]
        self.assertEqual(cast(list[list[str]], json.loads(output)), [["0.45"], ["0.45"], ["1", "1"], ["1", "1"]])

    def test_memory_bars_of_runs_not_on_natedev_are_see_through(self) -> None:
        """The user, 11-30 (List 893): these bars must not hide text that they meet."""
        chrome = shutil.which("google-chrome")
        if chrome is None:
            self.skipTest("Chrome is required for the remote bar style check.")
        script = """
document.documentElement.style.setProperty('--remote-memory-light', '#626a78');
const remote = document.createElement('div'); remote.className = 'b seg-remote';
const local = document.createElement('div'); local.className = 'b seg-used';
document.body.append(remote, local);
document.querySelector('#result').textContent = JSON.stringify(
  [getComputedStyle(remote).backgroundColor, getComputedStyle(local).backgroundColor]);
"""
        with tempfile.TemporaryDirectory(prefix="remote-bar-alpha-") as folder:
            page = Path(folder) / PAGE_NAME
            document = memory_feed.page_document(0).replace("</body>",
                '<output id="result"></output><script>' + script + '</script></body>')
            _ = page.write_text(document, encoding="utf-8")
            result = chrome_page_dom(chrome, page.as_uri(), (1440, 900))
        self.assertEqual(result.returncode, 0, result.stderr)
        output = result.stdout.partition('<output id="result">')[2].partition("</output>")[0]
        remote, local = cast(list[str], json.loads(output))
        match = re.fullmatch(r"color\(srgb ([\d.]+) ([\d.]+) ([\d.]+) / ([\d.]+)\)", remote)
        assert match is not None, remote
        self.assertEqual([round(float(channel) * 255) for channel in match.groups()[:3]], [0x62, 0x6a, 0x78])
        self.assertEqual(float(match.group(4)), 0.35)
        # A local bar keeps its solid color.
        self.assertRegex(local, r"^rgb\(")

    def test_taken_shows_on_a_bar_under_the_memory_bar_and_not_in_the_heads(self) -> None:
        """The user, 11-30 (List 891): taken past the cap runs over the cap line with an over-cap callout."""
        document = memory_feed.page_document(0)
        for removed in ('id="cap-value"', 'id="walk-sum"', 'class="walk-sum"'):
            self.assertNotIn(removed, document)
        for shown in ('id="taken"', 'id="taken-in"', 'id="taken-over"', 'id="tv-taken"', 'id="tv-over"', 'id="cap-line"'):
            self.assertIn(shown, document)

    def test_kept_place_row_has_a_number_and_leaves_the_wait_bars_in_order(self) -> None:
        unit_open = '<span class="staff-name" data-color-text="role.unit-director">'
        setup = ("globalThis.window=globalThis;" + staff_names.script({})[8:-9]
            + f"staffNames.set({{}}, {json.dumps(unit_open)});")
        held = self.kept_place_row()
        reading = {"total": 64, "read_at": 200, "queueControls": {"canMove": True},
            "held_places": [held],
            "waiters": [{"name": "phases", "unit": "phases", "since": 40, "need": 2,
                         "targets": held["targets"], "move": {"row_id": "first"}},
                        {"name": "research", "since": 60, "need": 3, "move": {"row_id": "last"}}]}
        render = "(()=>{" + setup + "renderWalk(data); return $('walk').innerHTML;})()"
        html = self.page_expression(render, reading, walk=True)
        grid = ElementTree.fromstring(f"<root>{html}</root>")
        kept = grid.find(".//div[@data-tip='held:4242-99']")
        assert kept is not None
        self.assertNotIn("wait", kept.get("class", "").split())
        self.assertIsNone(kept.find(".//button"))
        self.assertIsNone(kept.find(".//div[@class='track']"))
        self.assertEqual(step_text(kept, ".//span[@class='name']"), "queue: place kept")
        colored = kept.find(".//span[@class='name']/span[@data-color-text='role.unit-director']")
        assert colored is not None
        self.assertEqual(colored.text, "queue")
        self.assertEqual(colored.tail, ": place kept")
        self.assertEqual(kept.findtext(".//span[@class='owner']"), "its last run failed in lint")
        self.assertEqual(grid.findall(".//*[@class='unit']"), [])
        table = grid.find(".//tr[@data-tip='held:4242-99']")
        assert table is not None
        self.assertNotIn("wait", table.get("class", "").split())
        self.assertEqual([table.findtext(f"./td[@class='{name}']") for name in ("place", "duration")],
                         ["2", "until 22:37"])
        # List 834: the kept place shows its Step in the cell of a run row. List 1093 removed the Verify column.
        self.assertIsNone(table.find("./td[@class='verify']"))
        self.assertEqual(step_text(table, "./th[@class='step']"), "mend")
        self.assertEqual(len(table), len(grid.findall(".//tr[@class='queue-head']/th")))
        self.assertEqual(sum(int(cell.get("colspan", "1")) for cell in table), len(grid.findall(".//thead/tr/th")))
        # List 595: a kept place has a New item button, as a queue row has.
        button = table.find("./td[@class='row-action']/button[@class='row-add']")
        assert button is not None
        self.assertEqual(button.get("aria-label"), "New item for queue kept place")
        machine = table.find("./td[@class='machine']")
        waiting_machine = grid.find(".//tr[@data-tip='wait:fixture-wait-0']/td[@class='machine']")
        assert machine is not None and waiting_machine is not None
        self.assertEqual(ElementTree.tostring(machine), ElementTree.tostring(waiting_machine))
        self.assertEqual([(icon.attrib["class"], icon.attrib["aria-label"]) for icon in machine],
                         [("machine machine-icon dim", "natedev"), ("machine machine-icon dim", "mac-linux")])
        wait_rows = [row for row in grid.findall(".//div") if "wait" in row.get("class", "").split()]
        self.assertEqual([row.get("data-tip") for row in wait_rows], ["wait:fixture-wait-0", "wait:fixture-wait-1"])
        self.assertTrue(all(row.find(".//div[@class='track']") is not None for row in wait_rows))
        self.assertEqual(step_text(grid, ".//tr[@data-tip='wait:fixture-wait-1']/td[@class='place']"), "3")
        reading["held_places"] = [{**held, "failed_step": ""}]
        html = self.page_expression(render, reading, walk=True)
        self.assertNotIn("its last run failed", str(html))
        reading["held_places"] = [{**held, "failed_step": held["step"]}]
        html = self.page_expression(render, reading, walk=True)
        grid = ElementTree.fromstring(f"<root>{html}</root>")
        self.assertEqual(grid.findtext(".//div[@data-tip='held:4242-99']//span[@class='owner']"), "its last run failed")

    def test_queue_drag_updates_the_kept_place_before_the_next_view(self) -> None:
        first = {"row_id": "first", "kept_before": 0}
        last = {"row_id": "last", "kept_before": 1}
        line = {"revision": "original", "members": [first, last], "kept_runs": ["4242-99"]}
        reading = {"total": 64, "read_at": 200, "move_revision": "original",
            "move_line": line,
            "held_places": [self.kept_place_row()],
            "waiters": [{"name": "phases", "since": 70, "order_since": 40, "place": 1, "move": first},
                        {"name": "cloud", "kind": "cloud", "since": 60},
                        {"name": "research", "since": 60, "order_since": 60, "place": 3, "move": last}]}
        result = self.page_expression("""(() => {
          const snapshot = JSON.stringify(data);
          const positions = reading => queueRows(reading.waiters, reading.held_places)
            .map(row => [row.key, row.position ?? row.place ?? null]);
          const original = positions(data);
          queueDrag = {reading:data, items:queueItems(data), row:data.waiters[2], pointer:null};
          previewQueueMove(data.waiters[0]);
          const preview = positions(painted);
          const previewHover = pageTooltipHtml("held:4242-99", data).includes("place 3");
          // A head drop goes ahead of the kept place too (List 835): the service orders kept places with the waits.
          queueMoves = [{id:"move", rowId:"last", drop:{kind:"QueueHeadDrop"}, answeredAt:0}];
          const confirmed = queueReading(data);
          showWalk(confirmed);
          const confirmedHover = pageTooltipHtml("held:4242-99", data).includes("place 3");
          return [original, preview, positions(confirmed), queuePlace(confirmed, "last"),
            previewHover, confirmedHover, snapshot === JSON.stringify(data)];
        })()""", reading, walk=True, queue_move=True)
        self.assertEqual(result, [
            [["fixture-wait-0", 1], ["4242-99", 2], ["fixture-wait-1", None], ["fixture-wait-2", 3]],
            [["fixture-wait-2", 1], ["fixture-wait-1", None], ["fixture-wait-0", 2], ["4242-99", 3]],
            [["fixture-wait-2", 1], ["fixture-wait-1", None], ["fixture-wait-0", 2], ["4242-99", 3]],
            1, True, True, True])

    def test_kept_place_has_the_move_handle_of_a_waiting_step(self) -> None:
        # List 835: a kept place draws the grip of a waiting row when it has a movable member.
        waiting = {"name": "phases", "since": 40, "need": 2, "move": {"row_id": "first"}}
        cases: tuple[tuple[dict[str, str | bool] | None, bool, list[str]], ...] = (
                 ({"row_id": "kept-1", "movable": True}, True, ["first", "kept-1"]),
                 ({"row_id": "kept-1", "movable": False}, True, ["first"]),
                 (None, True, ["first"]),
                 ({"row_id": "kept-1", "movable": True}, False, []))
        for move, can_move, expected in cases:
            with self.subTest(move=move, can_move=can_move):
                held = {**self.kept_place_row(), **({"move": move} if move else {})}
                reading = {"total": 64, "read_at": 200, "queueControls": {"canMove": can_move},
                           "held_places": [held], "waiters": [waiting]}
                html = self.page_expression("(renderWalk(data), $('walk').innerHTML)", reading, walk=True)
                grid = ElementTree.fromstring(f"<root>{html}</root>")
                grips = grid.findall(".//button[@class='queue-grip']")
                self.assertEqual([grip.get("data-move-id") for grip in grips], expected)
                if "kept-1" in expected:
                    kept = grid.find(".//tr[@data-tip='held:4242-99']/td[@class='place']/button")
                    assert kept is not None
                    self.assertEqual(kept.get("aria-label"), "Move queue kept place")

    def test_queue_drag_moves_a_kept_place_and_names_it_in_the_request(self) -> None:
        first = {"row_id": "first", "kept_before": 0}
        last = {"row_id": "last", "kept_before": 1}
        kept = {"row_id": "kept-1", "movable": True, "kept_before": 0}
        line = {"revision": "original", "members": [first, last], "kept_runs": ["4242-99"], "kept": [kept]}
        reading = {"total": 64, "read_at": 200, "move_revision": "original", "move_line": line,
            "held_places": [{**self.kept_place_row(), "move": kept}],
            "waiters": [{"name": "phases", "since": 70, "place": 1, "move": first},
                        {"name": "research", "since": 60, "place": 3, "move": last}]}
        result = self.page_expression("""(() => {
          const positions = reading => queueRows(reading.waiters, reading.held_places)
            .map(row => [row.key, row.position ?? row.place]);
          const keptRow = data.held_places[0];
          queueDrag = {reading:data, items:queueItems(data), row:keptRow, pointer:null};
          previewQueueMove(data.waiters[1]);
          const after = [positions(painted), queueDrag.destination, painted.move_line.kept_runs,
            painted.move_line.members.map(member => [member.row_id, member.kept_before])];
          previewQueueMove(data.waiters[0]);
          const head = [positions(painted), queueDrag.destination, queuePlace(painted, "kept-1")];
          return [after, head];
        })()""", reading, walk=True, queue_move=True)
        self.assertEqual(result, [
            [[["fixture-wait-0", 1], ["fixture-wait-1", 2], ["4242-99", 3]],
             {"kind": "QueueDrop", "neighbor": "last", "side": "after"}, ["4242-99"],
             [["first", 0], ["last", 0]]],
            [[["4242-99", 1], ["fixture-wait-0", 2], ["fixture-wait-1", 3]],
             {"kind": "QueueHeadDrop"}, 1]])

    def test_confirmed_line_orders_moved_kept_places(self) -> None:
        # The service reply names the kept places in their new order; the page follows it.
        first = {"row_id": "first", "kept_before": 0}
        second = {**self.kept_place_row(), "key": "5151-1", "failed_run": "5151-1", "position": 3,
                  "move": {"row_id": "kept-2"}}
        reading = {"total": 64, "read_at": 200, "move_revision": "original",
            "held_places": [{**self.kept_place_row(), "move": {"row_id": "kept-1"}}, second],
            "waiters": [{"name": "phases", "since": 70, "place": 1, "move": first}]}
        line = {"revision": "confirmed", "members": [{"row_id": "first", "kept_before": 1}],
                "kept_runs": ["5151-1", "4242-99"], "kept": [{"row_id": "kept-2"}, {"row_id": "kept-1"}]}
        result = self.page_expression("""(() => {
          const confirmed = queueWithOrder(data, data.line);
          return [confirmed.queueReady ?? true, queueRows(confirmed.waiters, confirmed.held_places)
            .map(row => [row.key, row.position ?? row.place, row.move.row_id])];
        })()""", {**reading, "line": line}, walk=True, queue_move=True)
        self.assertEqual(result, [True, [["5151-1", 1, "kept-2"], ["fixture-wait-0", 2, "first"], ["4242-99", 3, "kept-1"]]])

    def test_queue_drag_counts_a_hidden_waiter_before_the_kept_place(self) -> None:
        first = {"row_id": "first", "kept_before": 0}
        hidden = {"row_id": "hidden", "kept_before": 0}
        moving = {"row_id": "moving", "kept_before": 1}
        last = {"row_id": "last", "kept_before": 1}
        # The service sends kept_before in queue order, so the hidden wait stands before the kept place.
        line = {"revision": "original", "members": [first, hidden, moving, last], "kept_runs": ["4242-99"]}
        reading = {"total": 64, "read_at": 200, "move_revision": "original", "move_line": line,
            "held_places": [{**self.kept_place_row(), "position": 3}],
            "waiters": [{"name": "first", "since": 35, "place": 1, "move": first},
                        {"name": "moving", "since": 60, "place": 4, "move": moving},
                        {"name": "last", "since": 55, "place": 5, "move": last}]}
        confirmed = {**line, "revision": "confirmed", "members": [first, hidden, last, moving]}
        result = self.page_expression("""(() => {
          const kept = reading => reading.held_places[0].position;
          queueDrag = {reading:data, items:queueItems(data), row:data.waiters[1], pointer:null};
          previewQueueMove(data.waiters[2]);
          const preview = kept(painted);
          queueMoves = [{id:"move", rowId:"moving", drop:{kind:"QueueDrop", neighbor:"last", side:"after"}, answeredAt:0}];
          const confirmed = queueReading(data);
          showWalk(confirmed);
          const published = {...data, move_revision:"confirmed", move_line:data.confirmed,
            held_places:[{...data.held_places[0], position:3}],
            waiters:[data.waiters[0], {...data.waiters[2], place:4}, {...data.waiters[1], place:5}]};
          return [preview, kept(confirmed), kept(queueReading(published)),
            queuePlace(confirmed, "moving"), painted.waiters.map(row => row.place)];
        })()""", {**reading, "confirmed": confirmed}, walk=True, queue_move=True)
        self.assertEqual(result, [3, 3, 3, 5, [1, 4, 5]])

    def test_kept_place_hover_uses_the_saved_jobs_match_rule(self) -> None:
        now = datetime(2026, 11, 24, tzinfo=UTC).timestamp()
        for job, expected in (("test-all", "same repository and test family"),
                              ("lint", "same repository and job")):
            with self.subTest(job=job):
                kept = admission_records.HeldPlace("queue", "fixture", job, now - 60, now, now + 60,
                    "4242-99", ("natedev",), 1, "failed", failed_step="lint", position=2)
                row = memory_feed.held_place_row(kept, UTC, read_step_names())
                html = self.page_expression("tooltipHtml('held:4242-99', data)", {"held_places": [row]}, walk=True)
                self.assertIn(f"({expected})", str(html))

    def test_kept_place_hover_names_the_failure_and_the_deadline(self) -> None:
        reading = {"held_places": [self.kept_place_row()]}
        html = self.page_expression("tooltipHtml('held:4242-99', data)", reading, walk=True)
        tip = ElementTree.fromstring(str(html))
        self.assertEqual([(node.tag, node.get("class"), node.text) for node in tip[:2]],
                         [("dt", "title", "Kept place"), ("dd", "title", "place 2")])
        fields = {"Unit": "queue", "Failed run": "4242-99", "Failed step": "lint",
                  "Failed at": "22:07 PST", "Kept until": "22:37 PST"}
        self.assertEqual({node.text: tip[index + 1].text for index, node in enumerate(tip)
                          if node.tag == "dt" and index > 0}, fields)
        self.assertEqual(tip.findtext("dd[@class='long']"),
            "If the next run of unit queue (same repository and job) arrives before 22:37 PST, "
            + "it starts from place 2. Runs behind place 2 do not wait for it.")

    @staticmethod
    def kept_place_row() -> dict[str, object]:
        return {"kind": "held", "key": "4242-99", "since": 50, "position": 2, "unit": "queue",
                "failed_run": "4242-99", "failed_step": "lint", "failed_at": "22:07 PST",
                "kept_until": "22:37 PST", "targets": ["natedev", "mac-linux"], "match_rule": "same repository and job",
                "verify": "lint", "step": "mend"}

    def test_guest_row_shows_confirmation_and_caller(self) -> None:
        for guest, state in (({"guest_run": {"attempt": "fixture-attempt"}}, ""),
                             ({"guest_unconfirmed": True}, "not confirmed")):
            with self.subTest(state=state):
                reading = {"total": 64, "read_at": 200, "walk": [{
                    "name": "phases: test affected", "title": {"unit": "phases", "step": "test affected"},
                    "caller": "phases", "machine": "mac-linux", "machine_name": "mac-linux", "started_at": 100,
                    "used": {"kind": "RunUseUnavailable", "reason": "remote memory is unavailable"},
                    "progress": {"kind": "NoProgress"}, **guest}]}
                table, tip = cast(tuple[str, str], self.page_expression(
                    "(renderWalk(data), [$('walk').innerHTML, tipText('row:fixture-run-0', data).join('\\n')])",
                    reading, walk=True))
                row = ElementTree.fromstring(f"<root>{table}</root>").find(".//tr[@data-tip='row:fixture-run-0']")
                assert row is not None
                machine = row.find("td[@class='machine']")
                assert machine is not None
                self.assertEqual([(icon.get("class"), icon.get("aria-label"), icon.get("data-machine")) for icon in machine],
                                 [("machine machine-icon run", "mac-linux", "mac-linux")])
                self.assertEqual("".join(machine.itertext()).strip(), "")
                label = row.find("td[@class='machine-label']")
                assert label is not None
                self.assertEqual("".join(label.itertext()), f"mac-linux {state}".rstrip())
                for column in ("place", "done", "vcpus"):
                    self.assertEqual(row.findtext(f"td[@class='{column}']"), "—")
                self.assertIn("Caller  phases", tip)
                self.assertIn("Runs on  mac-linux", tip)
                self.assertNotIn("Guest attempt", tip)
                self.assertNotIn("fixture-attempt", tip)

    def test_guest_and_mac_rows_use_the_same_memory_markup(self) -> None:
        reading = {"total": 64, "read_at": 200, "walk": [
            {"name": "test affected", "machine": "mac-linux", "guest_unconfirmed": True,
             "used": {"kind": "RunUseUnavailable", "reason": "remote memory is unavailable"}},
            {"name": "terminal: build", "machine": "mac", "kind": "mac-build",
             "used": {"kind": "MacMemoryUnavailable"}}]}
        table = self.page_expression("(renderWalk(data), $('walk').innerHTML)", reading, walk=True)
        chart = ElementTree.fromstring(f"<root>{table}</root>")
        for key in ("fixture-run-0", "fixture-run-1"):
            memory = chart.find(f".//div[@data-run='{key}']/div[@class='row-memory']")
            assert memory is not None
            self.assertEqual([(cell.get("class"), cell.text) for cell in memory],
                             [("track", None), ("amounts", "no memory reading")])

    def test_guest_shows_one_running_icon_and_names_targets_in_the_hover(self) -> None:
        targets = ["natedev", "mac-linux"]
        reading = {"total": 64, "read_at": 200, "walk": [{
            "name": "guest", "guest_run": {"attempt": "fixture-attempt"}, "machine": "mac-linux",
            "targets": targets, "progress": {"kind": "RowProgress", "phase": "testing", "done": 2, "total": 5,
                                             "unit": "modules"}}],
            "waiters": [{"name": "gate", "machine": "natedev", "targets": targets, "since": 100}]}
        rendered, tip = cast(tuple[str, str], self.page_expression(
            "(renderWalk(data), [$('walk').innerHTML, tipText('row:fixture-run-0', data).join('\\n')])",
            reading, walk=True))
        table = ElementTree.fromstring(f"<root>{rendered}</root>")
        running = table.find(".//tr[@data-tip='row:fixture-run-0']/td[@class='machine']")
        waiting = table.find(".//tr[@data-tip='wait:fixture-wait-0']/td[@class='machine']")
        assert running is not None and waiting is not None
        self.assertEqual([(icon.get("class"), icon.get("aria-label"), icon.get("data-machine")) for icon in running],
                         [("machine machine-icon run", "mac-linux", "mac-linux")])
        self.assertEqual("".join(running.itertext()).strip(), "")
        self.assertIn("Runs on  mac-linux", tip.splitlines())
        self.assertIn("Targets  natedev or mac-linux", tip.splitlines())
        self.assertIn("Testing  2 of 5 modules · 40.0%", tip.splitlines())
        self.assertNotIn("Guest attempt", tip)
        self.assertNotIn("fixture-attempt", tip)
        self.assertEqual([(icon.get("class"), icon.get("aria-label"), icon.get("data-machine")) for icon in waiting],
                         [("machine machine-icon dim", target, target) for target in targets])

    def test_ci_service_tooltip_names_both_runners_and_only_cargo_has_a_queue_row(self) -> None:
        ram = {**RAM_FIXTURE, "build_tools_bytes": 1_024 * MIB, "rust_analyzer_bytes": 304 * MIB,
               "sccache_bytes": 0, "other_build_tools_bytes": 0, "ci_bytes": 0,
               "build_covered_bytes": GIB, "build_target_bytes": GIB,
               "ci_services": [{"name": "hana-linux-1", "bytes": 704 * MIB},
                               {"name": "hana-linux-2", "bytes": 16 * MIB}]}
        cargo = {"name": "hana CI: nextest", "ci_label": "hana CI · hana-linux-1",
                 "title": {"unit": "", "step": "hana CI · hana-linux-1"}, "pid": 702}
        data = {"total": 64, "cap": 48, "read_at": 200, "ram": ram}
        for admitted in (False, True):
            with self.subTest(admitted=admitted):
                service = {"name": "hana CI", "pid": 701, "ci": True, "admitted": True}
                current = {**data, "ram": {**ram, "queued_builds_bytes": 3 * GIB if admitted else 0,
                                            "room_bytes": (43 if admitted else 46) * GIB},
                           "walk": [service, {**cargo, "queued": True, "used": 3, "started_at": 100}]
                           if admitted else [service],
                           "waiters": [] if admitted else [{**cargo, "since": 100, "need": 3}]}
                markup, tip, title, taken = cast(tuple[str, list[str], str, str], self.page_expression(
                    "(renderWalk(data), [$('walk').innerHTML, tipText('tools', data), "
                    + "$('walk-title').textContent, $('tv-taken').textContent])", current, walk=True))
                root = ElementTree.fromstring(f"<root>{markup}</root>")
                running = root.findall(".//tr[@data-tip='row:fixture-run-1']")
                waiting = root.findall(".//tr[@data-tip='wait:fixture-wait-0']")
                self.assertEqual((len(running), len(waiting)), (int(admitted), int(not admitted)))
                self.assertFalse(root.findall(".//*[@data-tip='tools']"))
                self.assertFalse(root.findall(".//*[@data-tip='row:fixture-run-0']"))
                self.assertEqual(title, f"Running, in start order ({int(admitted)})")
                # The user, 11-30 (List 891): the taken amount shows under the Memory bar, not in the Running head.
                self.assertEqual(taken, f"{5 if admitted else 2}.0")
                self.assertIn("+ hana CI service hana-linux-1  0.7 GiB", tip[1])
                self.assertIn("+ hana CI service hana-linux-2  <0.1 GiB", tip[1])

    def test_mac_row_uses_its_stage_step_name_memory_and_aligned_tooltip(self) -> None:
        for stage, expected in (("MacBuilding", "building"), ("MacTesting", "testing"),
                                ("MacTestingCounter", "testing"), ("MacStageUnavailable", "—")):
            with self.subTest(stage=stage):
                row = {"kind": "mac-build", "name": "hana nextest", "unit": "trunk", "pid": 710001,
                       "title": {"unit": "trunk", "step": "hana nextest"},
                       "machine": "mac", "vcpus": 12, "repository": "hana", "showrunner": "hana", "started_at": 100, "read_at": 190,
                       "used": 3.5, "stage": {"kind": stage}}
                data = {"total": 64, "cap": 48, "taken": 4, "read_at": 200, "walk": [row], "waiters": []}
                result = cast(list[str], self.page_expression(
                    "(renderWalk(data), [$('walk').innerHTML, tooltipHtml('row:fixture-run-0', data)])", data, walk=True))
                table = ElementTree.fromstring(f"<root>{result[0]}</root>")
                metadata = table.find(".//tr[@data-tip='row:fixture-run-0']")
                assert metadata is not None
                self.assertEqual(metadata[0].text, expected)
                vcpus = metadata.find("td[@class='vcpus']")
                assert vcpus is not None
                self.assertEqual(step_text(metadata, "th[@class='step']"), "hana nextest")
                self.assertEqual(table.findtext(".//div[@data-run='fixture-run-0']//span[@class='name']"), "trunk")
                self.assertEqual(vcpus.text, "12")
                owner = table.find(".//div[@data-run='fixture-run-0']/span/span[@class='owner']")
                assert owner is not None
                self.assertEqual(owner.text, "hana")
                tooltip = ElementTree.fromstring(result[1])
                labels = [cell.text for cell in tooltip.findall("dt")]
                values = ["".join(cell.itertext()) for cell in tooltip.findall("dd")]
                self.assertEqual(labels, ["trunk · hana nextest", "Showrunner", "Tokens", "Runs on", "Reading age", "In queue cap"])
                self.assertEqual(values, ["running 2m", "hana", "—", "", "10s", "no"])
                # nate, 12-16 (L2918): Runs on shows the mac icon, not the word.
                runs_on = tooltip.findall("dd")[3]
                self.assertEqual([icon.get("aria-label") for icon in runs_on], ["mac"])

    def test_mac_failed_reading_shows_a_short_status_and_unknown_cells(self) -> None:
        data = {"total": 64, "cap": 48, "taken": 4, "read_at": 200, "waiters": [], "walk": [{
            "kind": "mac-unavailable", "name": "Mac builds", "unit": "—", "machine": "mac",
            "started_at": 0, "read_at": 0, "used": {"kind": "MacMemoryUnavailable"},
            "stage": {"kind": "MacStageUnavailable"}, "status": "Mac not read yet"}]}
        result = cast(list[str], self.page_expression(
            "(renderWalk(data), [$('walk').innerHTML, tooltipHtml('row:fixture-run-0', data)])", data, walk=True))
        root = ElementTree.fromstring(f"<root>{result[0]}</root>")
        row = root.find(".//tr[@data-tip='row:fixture-run-0']")
        assert row is not None
        for column in ("place", "duration", "vcpus"):
            self.assertEqual(row.findtext(f"td[@class='{column}']"), "—")
        self.assertIsNone(row.find("td[@class='pid']"))
        self.assertEqual(step_text(row, "th[@class='step']"), "")
        self.assertNotIn("unavailable", result[0] + result[1])
        self.assertEqual(result[1].count("Mac not read yet"), 1)

    def test_queue_notes_appear_once_in_their_row_tooltips(self) -> None:
        room = {"unavailable": "", "rows": [{"label": "Queue cap", "gib": 11.3},
            {"label": "− Builds", "gib": 3.2},
            {"label": "− Build reserved", "gib": 8.1}, {"label": "= Free", "gib": 0}]}
        for index, cause in enumerate(("memory", "its turn", "memory")):
            data = {"read_at": 200, "cap": 11.3,
                "ram": {**RAM_FIXTURE, "queued_builds_bytes": 3.2 * GIB, "build_tools_bytes": 0, "rust_analyzer_bytes": 0, "sccache_bytes": 0,
                        "other_build_tools_bytes": 0, "ci_bytes": 0, "build_target_bytes": 8.1 * GIB,
                        "build_covered_bytes": 8.1 * GIB, "room_bytes": 0},
                "waiters": [{"name": "port nextest", "unit": "port", "need": 1.9,
                "since": 100, "place": index+1, "why": cause, "free": 0, "runs_on": "natedev", "first_in_line": True,
                **({"head_room": room} if index == 0 else {})}]}
            with self.subTest(cause=cause):
                hover = cast(list[str], self.page_expression("tipText('wait:fixture-wait-0', data)", data))
                self.assertIn(f"Place in line  {index+1}\nWaits for  {cause}", hover[1])
                self.assertEqual(hover[1].count("Needs  1.9 GiB"), 1)
                self.assertNotIn("= Free", hover[1])
                self.assertNotIn("Short by", hover[1])
                self.assertNotIn("Build reserved is", hover[1])
                self.assertNotIn("queue priority:", hover[1])

    def test_fractional_memory_terms_add_shown_parts_and_keep_raw_shortage(self) -> None:
        ram = {**RAM_FIXTURE, "build_tools_bytes": 1.04 * GIB, "rust_analyzer_bytes": 1.04 * GIB,
               "sccache_bytes": 0, "other_build_tools_bytes": 0, "queued_builds_bytes": 1.04 * GIB,
               "ci_bytes": 1.04 * GIB, "build_covered_bytes": 1.04 * GIB, "build_target_bytes": 1.04 * GIB,
               "room_bytes": 1.04 * GIB}
        waiters: list[dict[str, object]] = [
            {"name": "first", "need": 1.04, "free": 1.0},
            {"name": "second", "need": 1.06, "free": 1.04},
            {"name": "head", "place": 3, "need": 1.06, "free": 1.04, "head_room": {"rows": [
                {"label": "Queue cap", "gib": 5.2}, {"label": "− Builds", "gib": 3.12},
                {"label": "− Build reserved", "gib": 1.04}, {"label": "= Free", "gib": 1.04}]}},
            {"name": "partial", "need": 1.06, "free": 0.5},
            {"name": "after a slot", "need": 1.5, "free": 2.0}]
        data = {"ram": ram, "cap": 5.2, "walk": [{"name": "build", "used": 1.04, "reserved": 1.04, "queued": True}],
                "waiters": waiters}
        tips = cast(list[list[dict[str, object]]], self.page_expression(
            "['g-builds','row:fixture-run-0'].map(key => tooltipRows(key, data))", data))
        # Each step as the first in line shows its room.
        firsts = [cast(list[dict[str, object]], self.page_expression("tooltipRows('wait:first', data)",
                                                                    {**data, "waiters": [{**waiter, "key": "first", "first_in_line": True}]})) for waiter in waiters]
        for first in firsts:
            self.assertFalse({str(row["label"]) for row in first} & set(WAIT_MEMORY_LABELS))
            self.assertEqual([row["label"] for row in first if str(row["value"]).endswith(" GiB")], ["Needs"])
        behind = cast(list[dict[str, object]], self.page_expression("tooltipRows('wait:fixture-wait-1', data)", data))
        self.assertEqual([row["label"] for row in behind if str(row["value"]).endswith(" GiB")], ["Needs"])
        self.assertEqual([row["value"] for row in tips[0] if row["kind"] != "caption"],
                         ["3.1 GiB", "2.1 GiB", "1.0 GiB"])
        run = dict(zip(("Uses", "+ Build reserved"), cast(list[str], self.page_expression(BAR_AMOUNTS, data)), strict=True))
        self.assertEqual((run["Uses"], run["+ Build reserved"]), ("1.0 GiB", "1.1 GiB"))
        self.assertFalse({"Uses", "+ Build reserved", "= In queue cap"} & {row["label"] for row in tips[1]})
        head_wait = {str(row["label"]): str(row["value"]) for row in firsts[2]}
        cap = cast(list[dict[str, object]], self.page_expression("tooltipRows('cap', data)", data))
        cap_fields = {str(row["label"]): str(row["value"]) for row in cap}
        self.assertEqual(run["+ Build reserved"], cap_fields["+ Build reserved"])
        self.assertEqual(run["Uses"], next(row["value"] for row in tips[0] if row["label"] == "+ Queued builds"))
        head_data = {**data, "waiters": [{**waiters[2], "key": "first", "first_in_line": True}]}
        head_cap = cast(list[dict[str, object]], self.page_expression("tooltipRows('cap', data)", head_data))
        head_cap_fields = {str(row["label"]): str(row["value"]) for row in head_cap}
        for head_name, cap_name in (("Queue cap", "Queue cap"), ("− Builds", "Builds"),
                                   ("− Build reserved", "+ Build reserved"), ("= Free", "+ Free")):
            self.assertNotIn(head_name, head_wait)
            self.assertIn(cap_name, head_cap_fields)
        room: dict[str, object] = {"head_room": {"rows": [
            {"label": "Queue cap", "gib": 13.049}, {"label": "− Builds", "gib": 7},
            {"label": "− Build reserved", "gib": 6}, {"label": "= Free", "gib": 0.049}]}}
        for head_room in ({}, room):
            with self.subTest(head_room=head_room):
                tiny = {"cap": 13.049, "ram": {**RAM_FIXTURE, "room_bytes": round(0.049 * GIB)},
                        "waiters": [{"name": "tiny", "need": 0.051, "free": 0.049,
                                     "first_in_line": True, **head_room}]}
                hover = cast(list[str], self.page_expression("tipText('wait:fixture-wait-0', data)", tiny))
                self.assertIn("Needs  <0.1 GiB", hover[1])
                self.assertNotIn("Free", hover[1])
                self.assertNotIn("Short by", hover[1])

    def memory_rounding_cases(self) -> list[tuple[str, str, dict[str, object], object]]:
        one_gib_build: dict[str, object] = {
            **RAM_FIXTURE, "build_tools_bytes": 1.02 * GIB, "rust_analyzer_bytes": 1.02 * GIB,
            "sccache_bytes": 0, "other_build_tools_bytes": 0, "queued_builds_bytes": 0, "ci_bytes": 0,
            "build_covered_bytes": 1.02 * GIB, "room_bytes": 1.02 * GIB,
        }

        def head(room: float, earlier: float, free: float, need: float, used: float = 1.02,
                 reserved: float = 1.02) -> dict[str, object]:
            cap = used + reserved + room
            return {"ram": {**one_gib_build, "room_bytes": room * GIB, "build_tools_bytes": used * GIB,
                            "rust_analyzer_bytes": used * GIB, "build_covered_bytes": reserved * GIB},
                    "cap": cap, "waiters": [
                {"name": "build", "need": need, "first_in_line": True, "head_room": {"rows": [
                    {"label": "Queue cap", "gib": cap}, {"label": "− Builds", "gib": used},
                    {"label": "− Build reserved", "gib": reserved}, {"label": "− Earlier waiters", "gib": earlier},
                    {"label": "= Head room", "gib": free},
                ]}},
            ]}

        def outside(other: float, swap: float, adjustment: float, no_counter: float = 0) -> dict[str, object]:
            return {"ram": {**RAM_FIXTURE, "desktop_bytes": other * GIB, "agents_bytes": other * GIB,
                "other_programs_bytes": other * GIB, "programs": [{"name": "Editor", "bytes": other * GIB}],
                "kernel_bytes": swap * GIB, "compressed_swap_bytes": swap * GIB,
                "kernel_structures_bytes": 0, "kernel_counters_bytes": 0, "cache_bytes": other * GIB,
                "unattributed_bytes": adjustment * GIB, "kernel_no_counter_bytes": no_counter * GIB}}

        def shared_ram(outside_gib: float) -> dict[str, object]:
            return {
                **one_gib_build, "total_bytes": (1.08 + outside_gib) * GIB,
                "available_bytes": 0.06 * GIB, "desktop_bytes": outside_gib * GIB,
                "build_covered_bytes": 0.02 * GIB, "build_target_bytes": 0.02 * GIB,
                "safety_covered_bytes": 0.02 * GIB, "safety_target_bytes": 0.02 * GIB,
                "swap_covered_bytes": 0, "swap_target_bytes": 0, "room_bytes": 0.02 * GIB,
                "agents_bytes": 0, "other_programs_bytes": 0, "programs": [], "smaller_program_count": 0,
                "kernel_bytes": 0, "compressed_swap_bytes": 0, "kernel_structures_bytes": 0,
                "kernel_counters_bytes": 0, "cache_bytes": 0, "unattributed_bytes": 0, "kernel_no_counter_bytes": 0,
            }

        head_values = "amounts('wait:fixture-wait-0')"
        outside_values = "[amounts('g-else'), amounts('unattributed')]"
        return [
            ("cap uses shown parts", "amounts('cap')", {"ram": one_gib_build, "cap": 3.06},
             ["3.1 GiB", "1.0 GiB", "1.0 GiB", "1.1 GiB"]),
            ("Taken stays within the cap", "amounts('taken')",
             {"cap": 8.989, "ram": {**one_gib_build, "room_bytes": 0.02 * GIB,
                                    "build_covered_bytes": 7.949 * GIB, "build_target_bytes": 7.962 * GIB,
                                    "build_missing_bytes": 0.013 * GIB}},
             ["9.0 GiB", "1.0 GiB", "8.0 GiB"]),
            # The user, 11-30 (List 880): a waiting row shows only Needs; the head room sums left the tooltip.
            ("head uses shown deductions", head_values, head(1.02, 0.154, 0.866, 0.87), ["0.9 GiB"]),
            ("small head room", head_values, head(0.952, 0.948, 0.004, 0.005), ["<0.1 GiB"]),
            ("signed cancellation", outside_values, outside(0.149, 0.149, -0.696),
             [["<0.1 GiB", "0.2 GiB", "0.2 GiB", "0.1 GiB", "0.1 GiB", "0.1 GiB", "-0.7 GiB"],
              ["-0.7 GiB", "0.0 GiB", "-0.7 GiB"]]),
            ("signed part below the threshold",
             "amounts('unattributed')", outside(0.149, 0.149, -0.696, -0.099),
             ["-0.7 GiB", "-<0.1 GiB", "-0.6 GiB"]),
            ("adjustments keep small labels",
             "[-1, 1].map(sign => tooltipRows('unattributed', {...data, "
             + "ram:{...data.ram,unattributed_bytes:sign * 0.099 * GIB}})[0].value)", {},
             ["-<0.1 GiB", "<0.1 GiB"]),
            ("Build tools keep their order", "amounts('tools')",
             {"ram": {**RAM_FIXTURE, "build_tools_bytes": 410 * MIB, "ci_bytes": 0, "rust_analyzer_bytes": 150 * MIB,
                      "sccache_bytes": 0, "python_tests_bytes": 120 * MIB,
                      "waiting_runs_bytes": 70 * MIB, "other_build_tools_bytes": 70 * MIB}},
             ["0.4 GiB", "0.1 GiB", "0.0 GiB", "0.1 GiB", "<0.1 GiB", "<0.1 GiB"]),
            ("compressed swap shares the Kernel reading",
             "[amounts('kernel')[1], compressedSwapNote(shownReading(data).memory.kernel)]",
             outside(0.146, 0.149, -0.729), ["0.2 GiB", "Of which compressed swap: 0.2 GiB."]),
            ("head and cap share Builds",
             "[amounts('cap'), " + head_values + "]", head(0.952, 0.948, 0.004, 0.005, 1.049, 1.051),
             [["3.1 GiB", "1.0 GiB", "1.1 GiB", "1.0 GiB"], ["<0.1 GiB"]]),
            ("Kernel keeps its measured order beside Desktop",
             "[amounts('g-else').slice(0, 5), amounts('kernel')]",
             {"ram": {**RAM_FIXTURE, "desktop_bytes": 0.36 * GIB, "agents_bytes": 0,
                      "other_programs_bytes": 0, "programs": [], "smaller_program_count": 0,
                      "kernel_bytes": 0.41 * GIB, "compressed_swap_bytes": 0.137 * GIB,
                      "kernel_structures_bytes": 0.137 * GIB, "kernel_counters_bytes": 0.136 * GIB,
                      "cache_bytes": 0, "unattributed_bytes": 0}},
             [["0.8 GiB", "0.4 GiB", "0.0 GiB", "0.0 GiB", "0.4 GiB"],
              ["0.4 GiB", "0.2 GiB", "0.1 GiB", "0.1 GiB"]]),
            ("Taken stays within the cap with small coverage and room",
             "[amounts('cap'), amounts('taken')]",
             {"cap": 1.198, "ram": {**one_gib_build, "build_tools_bytes": 1.049 * GIB,
                                   "rust_analyzer_bytes": 1.049 * GIB, "room_bytes": 0.079 * GIB,
                                   "build_covered_bytes": 0.07 * GIB, "build_target_bytes": 0.119 * GIB,
                                   "build_missing_bytes": 0.049 * GIB}},
             [["1.2 GiB", "1.1 GiB", "<0.1 GiB", "<0.1 GiB"], ["1.2 GiB", "1.1 GiB", "0.1 GiB"]]),
            ("small parts give the cap a range", "[amounts('cap'), capRange(), amounts('taken')]",
             {"cap": 1.198, "ram": {**one_gib_build, "build_tools_bytes": 1.049 * GIB,
                                   "rust_analyzer_bytes": 1.049 * GIB, "room_bytes": 0.050 * GIB,
                                   "build_covered_bytes": 0.099 * GIB, "build_target_bytes": 0.119 * GIB,
                                   "build_missing_bytes": 0.020 * GIB}},
             [["1.2 GiB", "1.1 GiB", "<0.1 GiB", "<0.1 GiB"], [11, 12, 13], ["1.2 GiB", "1.1 GiB", "0.1 GiB"]]),
            ("Kernel stays in order with a small child", "[amounts('g-else').slice(0, 5), amounts('kernel')]",
             {"ram": {**RAM_FIXTURE, "desktop_bytes": 0.36 * GIB, "agents_bytes": 0.12 * GIB,
                      "other_programs_bytes": 0, "programs": [], "smaller_program_count": 0,
                      "kernel_bytes": 0.39 * GIB, "compressed_swap_bytes": 0.30 * GIB,
                      "kernel_structures_bytes": 0.09 * GIB, "kernel_counters_bytes": 0,
                      "cache_bytes": 0, "unattributed_bytes": 0}},
             [["0.9 GiB", "0.4 GiB", "0.1 GiB", "0.0 GiB", "0.4 GiB"],
              ["0.4 GiB", "0.3 GiB", "<0.1 GiB", "0.0 GiB"]]),
            ("status uses the displayed room", "[amounts('room')[0], statusLine(shownReading(data))]",
             {"cap": 2.295, "ram": {**one_gib_build, "build_covered_bytes": 1.03 * GIB, "room_bytes": 0.245 * GIB},
              "memory_status": {"code": "one_running_memory_wait", "next_need_bytes": 0.5 * GIB,
                                "check_room_bytes": 0.245 * GIB}},
             ["0.2 GiB", "One build runs; another needs 0.5 GiB, but free is 0.2 GiB."]),
            ("Queued builds and Uses share the running step",
             "[amounts('queued'), bar(0), amounts('cap')]",
             {"cap": 1.321, "ram": {**one_gib_build, "build_tools_bytes": 0, "rust_analyzer_bytes": 0,
                                   "queued_builds_bytes": 1.055 * GIB, "build_covered_bytes": 0,
                                   "build_target_bytes": 0, "room_bytes": 0.266 * GIB},
              "walk": [{"name": "queued", "queued": True, "used": 1.055, "reserved": 0}]},
             [["1.0 GiB"], ["1.0 GiB"], ["1.3 GiB", "1.0 GiB", "0.0 GiB", "0.3 GiB"]]),
            ("The step reserve shares Build reserved",
             "[amounts('cap'), bar(0)]",
             {"cap": 1.282, "ram": {**one_gib_build, "build_tools_bytes": 0, "rust_analyzer_bytes": 0,
                                   "queued_builds_bytes": 1.01 * GIB, "build_covered_bytes": 0.138 * GIB,
                                   "build_target_bytes": 0.138 * GIB, "room_bytes": 0.134 * GIB},
              "walk": [{"name": "run", "queued": True, "used": 1.01, "reserved": 0.138}]},
             [["1.3 GiB", "1.0 GiB", "0.2 GiB", "0.1 GiB"], ["1.0 GiB", "0.2 GiB"]]),
            ("The wait shortage participates in the cap sum", "[amounts('cap'), " + head_values + "]",
             {"cap": 1.16, "ram": {**one_gib_build, "build_covered_bytes": 0, "build_target_bytes": 0,
                                  "room_bytes": 0.14 * GIB},
              "waiters": [{"name": "first", "first_in_line": True, "need": 0.289, "free": 0.14}]},
             [["1.2 GiB", "1.1 GiB", "0.0 GiB", "0.1 GiB"], ["0.3 GiB"]]),
            ("Swap totals share pool and member sums",
             "[amounts('g-swap')[0], amounts('swap-pool:builds_ci')[0], amounts('swap-pool:outside')[0], "
             + "amounts('swap:0')[0], ...[...shownReading(data).swapDisplay.members.values()].map(node => node.text)]",
             {"swap": {**SWAP_FIXTURE, "used_bytes": 2.28 * GIB, "builds_ci_bytes": 1.14 * GIB,
                       "outside_bytes": 1.14 * GIB},
              "swap_by": [{"name": "Smaller groups", "pool": "outside", "kind": "smaller", "bytes": 1.14 * GIB,
                           "members": [{"name": "one", "bytes": 0.57 * GIB}, {"name": "two", "bytes": 0.57 * GIB}]}]},
             ["2.3 GiB", "1.2 GiB", "1.1 GiB", "1.1 GiB", "583.7 MiB", "583.7 MiB"]),
            ("The preview uses the displayed memory",
             "(() => {const row = data.walk[0]; const key = 'row:fixture-run-0'; "
             + "const {memory} = buildStepEvidence(key, data, row, [], tooltipRows(key, data), data.limits).evidence; "
             + "return [amounts('g-builds')[0], memory.segments[0].text, memory.free_text, memory.cap_text];})()",
             {"cap": 1.321, "read_at": 200, "limits": new_item_dialog.BUILD_EVIDENCE_LIMITS,
              "ram": {**one_gib_build, "build_tools_bytes": 0, "rust_analyzer_bytes": 0,
                      "queued_builds_bytes": 1.055 * GIB, "build_covered_bytes": 0, "build_target_bytes": 0,
                      "room_bytes": 0.266 * GIB},
              "walk": [{"name": "queued", "queued": True, "used": 1.055, "reserved": 0}]},
             ["1.0 GiB", "1.0 GiB", "0.3 GiB", "1.3 GiB"]),
            ("The cap note and token wait reuse displayed amounts",
             "[capUnavailableNote(shownReading(data)), tooltipRows('row:fixture-run-0', data).at(-1).value, "
             + "tooltipRows('tokens',data).find(row => row.label === 'Pause below').value]",
             {"cap": None, "cap_text": "Cap unavailable", "tokens": {
                 "kind": "TokenPool", "total": 31, "free": 4, "memory_floor_bytes": 12.04 * GIB, "paused": True},
              "walk": [{"name": "run", "queued": True, "used": 3, "progress": {
                  "kind": "TokenWaitProgress", "memory_paused": True, "stage": "waiting for jobserver tokens"}}]},
             ["Cap unavailable; free RAM 30.0 GiB; safety 4.0 GiB; swap coming back 2.0 GiB; "
              + "kept aside 6.0 GiB; room 18.0 GiB",
              "waiting for jobserver tokens (memory under 12.0 GiB)", "12.0 GiB"]),
            ("Taken, Over cap and the reserve target share both sums",
             "[amounts('taken'), amounts('reserved'), amounts('shortfall')]",
             {"cap": 1.126, "ram": {**one_gib_build, "build_tools_bytes": GIB, "rust_analyzer_bytes": GIB,
                                   "build_covered_bytes": 0.126 * GIB, "build_missing_bytes": 0.126 * GIB,
                                   "build_target_bytes": 0.252 * GIB, "shortfall_bytes": 0.126 * GIB,
                                   "room_bytes": 0}},
             [["1.2 GiB", "1.0 GiB", "0.2 GiB", "1.1 GiB", "0.1 GiB"],
              ["0.1 GiB", "0.2 GiB", "0.1 GiB"], ["0.1 GiB", "0.1 GiB"]]),
            ("Scale and RAM share the total",
             "[amounts('ticks')[0], amounts('budget')[0]]", {"cap": 1.06, "ram": shared_ram(1.06)},
             ["2.1 GiB", "2.1 GiB"]),
            ("Scale uses the total that the parts require",
             "[amounts('ticks')[0], amounts('budget')[0]]",
             {"cap": 1.06, "ram": {**shared_ram(1.08), "total_bytes": 2.14 * GIB, "available_bytes": 0,
                                   "build_tools_bytes": 1.06 * GIB, "rust_analyzer_bytes": 1.06 * GIB,
                                   "build_covered_bytes": 0, "build_target_bytes": 0, "room_bytes": 0,
                                   "safety_covered_bytes": 0, "safety_target_bytes": 0}},
             ["2.2 GiB", "2.2 GiB"]),
            ("Builds keeps its order beside Everything else",
             "[amounts('cap'), amounts('budget')]", {"cap": 1.06, "ram": shared_ram(1.04)},
             [["1.1 GiB", "1.0 GiB", "<0.1 GiB", "<0.1 GiB"],
              ["2.1 GiB", "1.0 GiB", "<0.1 GiB", "1.0 GiB"]]),
            ("Taken and the cap share Builds and Build reserved",
             "[amounts('cap'), amounts('taken')]",
             {"cap": 1.259, "ram": {**one_gib_build, "build_covered_bytes": 0.14 * GIB,
                                   "build_target_bytes": 0.14 * GIB, "room_bytes": 0.099 * GIB}},
             [["1.3 GiB", "1.0 GiB", "0.2 GiB", "<0.1 GiB"], ["1.2 GiB", "1.0 GiB", "0.2 GiB"]]),
        ]

    def test_memory_rounding_preserves_measured_values_and_shown_sums(self) -> None:
        for name, expression, data, expected in self.memory_rounding_cases():
            with self.subTest(name=name):
                wrapper = """(() => {
                    const amounts = key => tooltipRows(key, data).map(row => row.value)
                      .filter(value => String(value).endsWith(' GiB'));
                    // nate, 12-01 (List 1086): Uses and Build reserved show on the row memory bar.
                    const bar = index => {
                      const row = data.walk[index], step = shownReading(data).stepReadings.get(row);
                      return [row.used > 0 ? step.used.text : '', row.reserved > 0 ? step.reserve.text : ''].filter(Boolean);
                    };
                    function capRange() {
                      const [cap, ...parts] = amounts('cap');
                      const small = parts.filter(value => value.startsWith('<')).length;
                      const tenths = value => Math.round(parseFloat(value) * 10);
                      const low = parts.filter(value => !value.startsWith('<'))
                        .reduce((sum, value) => sum + tenths(value), 0);
                      return [low, tenths(cap), low + small];
                    }
                """
                self.assertEqual(self.page_expression(wrapper + "return " + expression + "; })()", data, walk=True), expected)

    def test_memory_rounding_search_matches_exhaustive_choices(self) -> None:
        script = """(() => {
          function better(a, b) {
            if (a.order !== b.order) return a.order < b.order;
            if (a.sums !== b.sums) return a.sums < b.sums;
            if (Math.abs(a.distance - b.distance) > 1e-9) return a.distance < b.distance;
            const i = a.tie.findIndex((value, index) => value !== b.tie[index]);
            return i >= 0 && a.tie[i] > b.tie[i];
          }
          function verify(roots) {
            const nodes = [];
            function visit(node) {
              if (nodes.includes(node)) return;
              nodes.push(node);
              for (const [, child] of node.parts) visit(child);
              for (const sum of node.sums ?? []) sum.forEach(visit);
            }
            roots.forEach(visit);
            const units = nodes.map(node => node.unit ?? GIB);
            const raw = nodes.map((node, i) => typeof node.bytes === 'number' ? node.bytes / units[i] * 10 : 0);
            const ranges = raw.map((value, i) => units[i] === GIB && value && Math.abs(value) < 1
              ? [Math.min(0, Math.sign(value)), Math.max(0, Math.sign(value))] : [0, 0]);
            const options = raw.map((value, i) => {
              if (ranges[i].some(Boolean)) return [0];
              if (nodes[i].fixed) return [Math.sign(value) * Math.round(Math.abs(value))];
              return [...new Set([Math.floor(value), Math.ceil(value)])];
            });
            const sums = nodes.flatMap((node, i) =>
              [node.parts.map(([, child]) => child), ...(node.sums ?? [])].flatMap(parts => {
                const bytes = parts.reduce((sum, child) => sum + (typeof child.bytes === 'number' ? child.bytes : 0), 0);
                return parts.length && typeof node.bytes === 'number' && Math.abs(node.bytes - bytes) < 1
                  ? [[i, parts.map(child => nodes.indexOf(child))]] : [];
              }));
            function score(values) {
              let order = 0, badSum = 0;
              for (const [i, children] of sums) {
                for (const a of children) for (const b of children) {
                  if (nodes[a].bytes < nodes[b].bytes && values[a] * units[a] > values[b] * units[b]) ++order;
                }
                const margin = children.some(j => units[j] !== units[i])
                  ? Math.max(units[i], ...children.map(j => units[j])) / 2 : 0;
                const low = children.reduce((sum, j) => sum + (values[j] + ranges[j][0]) * units[j], 0);
                const high = children.reduce((sum, j) => sum + (values[j] + ranges[j][1]) * units[j], 0);
                if ((values[i] + ranges[i][1]) * units[i] + margin < low ||
                    (values[i] + ranges[i][0]) * units[i] - margin > high) ++badSum;
              }
              const distance = values.reduce((sum, value, i) =>
                sum + (ranges[i].some(Boolean) ? 0 : Math.abs(value - raw[i])), 0);
              return {order, sums: badSum, distance, tie: values.map(Math.abs)};
            }
            const shown = nodes.map((node, i) => {
              if (ranges[i].some(Boolean)) return node.text === (raw[i] < 0 ? '-<0.1 GiB' : '<0.1 GiB') ? 0 : NaN;
              return typeof node.bytes === 'number' ? Math.round(parseFloat(node.text) * 10) : 0;
            });
            if (shown.some((value, i) => !options[i].includes(value))) return false;
            const actual = score(shown);
            function search(values) {
              if (values.length === nodes.length) return !better(score(values), actual);
              return options[values.length].every(value => search([...values, value]));
            }
            return search([]);
          }
          const solve = memoryTotal;
          const misses = [];
          let name, searches = 0;
          memoryTotal = (...roots) => {
            ++searches;
            const result = solve(...roots);
            if (!verify(roots)) misses.push(name);
            return result;
          };
          for (const [label, reading] of data.cases) {
            name = label;
            const sample = {...reading, ram: reading.ram ?? data.ram};
            searches = 0;
            shownReading(sample);
            for (const row of sample.walk ?? []) tooltipRows('row:' + row.key, sample);
            for (const row of sample.waiters ?? []) tooltipRows('wait:' + row.key, sample);
            if (searches !== 1) misses.push(name + ' searches: ' + searches);
          }
          for (const [label, amounts] of [
            ['partial ceiling counts', [0.11, 0.14, 0.17, 0.201, 0.272, 0.293]],
            ['one ceiling count in order', [0.11, 0.14, 0.17, 0.12, 0.16, 0.13]],
          ]) {
            name = label;
            const parts = amounts.map(gib => memoryBreakdown(gib * GIB));
            const total = memoryBreakdown(sumMemory(parts.map(part => part.bytes)));
            addMemorySum(total, ...parts);
            const rows = parts.map(part => memoryBreakdown(part.bytes + GIB, [['Uses', part], ['Reserve', GIB]]));
            memoryTotal(total, ...rows);
          }
          return misses;
        })()"""
        cases = [(name, data) for name, _, data, _ in self.memory_rounding_cases()]
        self.assertEqual(self.page_expression(script, {"cases": cases}), [])

    def test_fractional_totals_and_negative_leaves_share_one_shown_value(self) -> None:
        ram: dict[str, object] = {**RAM_FIXTURE, "rust_analyzer_bytes": 1.02 * GIB, "sccache_bytes": 0,
               "other_build_tools_bytes": 0, "build_tools_bytes": 1.02 * GIB,
               "queued_builds_bytes": 0, "ci_bytes": 0, "build_covered_bytes": 1.02 * GIB, "build_target_bytes": 1.02 * GIB,
               "room_bytes": 1.02 * GIB, "desktop_bytes": 10 * GIB, "agents_bytes": 0,
               "programs": [], "smaller_programs_bytes": 0, "other_programs_bytes": 0,
               "compressed_swap_bytes": 0, "kernel_structures_bytes": 0, "kernel_counters_bytes": 0,
               "kernel_bytes": 0, "cache_bytes": 0, "unattributed_bytes": -GIB,
               "kernel_no_counter_bytes": 0, "available_bytes": 8.04 * GIB, "total_bytes": 18.06 * GIB}
        keys = ["tools", "g-builds", "cap", "taken", "g-free", "g-else", "budget"]
        tips = cast(list[list[dict[str, object]]], self.page_expression(
            "[" + ",".join(f"tooltipRows('{key}',data)" for key in keys) + "]",
            {"ram": ram, "cap": 3.06, "taken": 2.04}))
        for key, rows in zip(keys, tips, strict=True):
            with self.subTest(key=key):
                amounts = [round(float(str(row["value"]).split()[0]) * 10)
                           for row in rows if str(row["value"]).endswith(" GiB")]
                self.assertEqual(amounts[0], sum(amounts[1:]))
        self.assertEqual(tips[0][0]["value"], tips[1][2]["value"])
        self.assertEqual(tips[2][0]["value"], "3.1 GiB")
        self.assertEqual(tips[3][0]["value"], "2.0 GiB")
        self.assertEqual(tips[5][0]["value"], "9.0 GiB")
        self.assertEqual(tips[5][-1]["value"], "-1.0 GiB")
        ram = {**RAM_FIXTURE, "total_bytes": round(51.103 * GIB), "available_bytes": round(24.051 * GIB),
               "build_tools_bytes": 0, "rust_analyzer_bytes": 0, "sccache_bytes": 0, "other_build_tools_bytes": 0,
               "queued_builds_bytes": round(0.052 * GIB), "ci_bytes": 0, "room_bytes": round(12.051 * GIB)}
        values = self.page_expression("tooltipRows('budget', data).filter(row=>row.kind!=='caption').map(row=>row.value)",
                                      {"ram": ram})
        self.assertEqual(values, ["51.1 GiB", "<0.1 GiB", "24.1 GiB", "27.0 GiB"])

    def test_seeded_memory_tooltips_use_the_shown_inputs(self) -> None:
        rng = Random(173)
        readings: list[dict[str, object]] = []

        def amount() -> float:
            return rng.randrange(1, 4000) / 1000

        def raw_sum(ram: Mapping[str, object], *keys: str) -> float:
            return sum(cast(float, ram[key]) for key in keys)

        for sample in range(72):
            ram = {**RAM_FIXTURE, **{key: amount() * GIB for key in (
                "rust_analyzer_bytes", "sccache_bytes", "other_build_tools_bytes", "queued_builds_bytes",
                "ci_bytes", "build_covered_bytes", "room_bytes", "safety_covered_bytes", "safety_target_bytes",
                "swap_covered_bytes", "desktop_bytes", "agents_bytes", "compressed_swap_bytes",
                "kernel_structures_bytes", "kernel_counters_bytes", "cache_bytes", "unattributed_bytes",
                "kernel_no_counter_bytes", "smaller_programs_bytes")}}
            ram["programs"] = [{"name": "Editor", "bytes": amount() * GIB}]
            ram["other_programs_bytes"] = sum(cast(float, program["bytes"]) for program in
                cast(list[dict[str, object]], ram["programs"])) + cast(float, ram["smaller_programs_bytes"])
            ram["kernel_bytes"] = sum(cast(float, ram[key]) for key in
                ("compressed_swap_bytes", "kernel_structures_bytes", "kernel_counters_bytes"))
            growth, share, between, unread = amount(), amount() * 25, amount(), amount()
            swap_in, swap_share = amount(), amount() * 25
            if sample == 0:
                growth, share, between, unread = 10.1, 80, 0, 0
                ram.update(build_covered_bytes=8.04 * GIB, room_bytes=0.1 * GIB)
            if sample == 1:
                ram.update(safety_covered_bytes=0, safety_target_bytes=0.051 * GIB, swap_covered_bytes=0)
                swap_in, swap_share = 0.051, 100
            if sample in (2, 3, 4):
                growth, share, between, unread = (10.04 if sample == 4 else 10.06), 80, 0, 0
                covered = 8.02 if sample == 4 else 8.048
                ram.update(build_covered_bytes=covered * GIB, room_bytes={3: 0.01, 4: 0.005}.get(sample, 0) * GIB)
                ram["safety_target_bytes"] = ram["safety_covered_bytes"]
                swap_in, swap_share = cast(float, ram["swap_covered_bytes"]) / GIB, 100
            if sample == 5:
                growth, share, between, unread = 8.049, 100, 0.249, 0.214
                ram.update(build_covered_bytes=8.451 * GIB, swap_covered_bytes=6.653 * GIB, room_bytes=0)
                swap_in, swap_share = 8.32, 80
            if sample == 6:
                growth, share, between, unread = 7.06, 100, 0.451, 0.451
                ram.update(build_covered_bytes=7.949 * GIB, room_bytes=0.02 * GIB)
            if sample in (7, 8, 9):
                desktop, adjustment = {7: (3.0, -0.5), 8: (0.149, -0.696), 9: (0.149, -0.64)}[sample]
                ram.update(desktop_bytes=desktop * GIB, agents_bytes=0.149 * GIB,
                           kernel_bytes=0.149 * GIB, compressed_swap_bytes=0.149 * GIB,
                           kernel_structures_bytes=0, kernel_counters_bytes=0, cache_bytes=0.149 * GIB,
                           other_programs_bytes=0.149 * GIB, programs=[{"name": "Editor", "bytes": 0.149 * GIB}],
                           smaller_programs_bytes=0, kernel_no_counter_bytes=0,
                           unattributed_bytes=adjustment * GIB)
            build_target = (growth * share / 100 + between + unread) * GIB
            if sample in (2, 3):
                build_target = cast(float, ram["build_covered_bytes"])
            ram.update(build_target_bytes=build_target, swap_target_bytes=swap_in * swap_share / 100 * GIB)
            shortfall = 0.0
            for key in ("build", "safety", "swap"):
                target = cast(float, ram[f"{key}_target_bytes"])
                covered = cast(float, ram[f"{key}_covered_bytes"])
                missing = max(0, target - covered)
                ram[f"{key}_missing_bytes"] = missing
                shortfall += missing
            ram["shortfall_bytes"] = shortfall
            ram["build_tools_bytes"] = raw_sum(ram, "rust_analyzer_bytes", "sccache_bytes", "other_build_tools_bytes")
            builds = raw_sum(ram, "build_tools_bytes", "queued_builds_bytes", "ci_bytes")
            ram["cap_bytes"] = builds + raw_sum(ram, "build_covered_bytes", "room_bytes")
            ram["available_bytes"] = raw_sum(ram, "build_covered_bytes", "room_bytes",
                                            "safety_covered_bytes", "swap_covered_bytes")
            ram["total_bytes"] = builds + raw_sum(ram, "available_bytes", "desktop_bytes", "agents_bytes",
                                                  "kernel_bytes", "cache_bytes", "other_programs_bytes", "unattributed_bytes")
            room = cast(float, ram["room_bytes"]) / GIB
            earlier = min(room, amount())
            need, free = amount(), amount()
            if sample in (2, 3, 4):
                need, free = {2: (1.0, 1.04), 3: (1.0, 1.0), 4: (1.04, 1.0)}[sample]
            head_free = room - earlier
            status = "gpu_slot"
            if sample % 3 == 2:
                status = "one_running_memory_wait" if need > free else "pressure"
            used, reserved = amount(), amount()
            group_parts = [{"who": name, "gib": amount()} for name in ("Editor", "Indexer")]
            readings.append({
                "cap": ram["cap_bytes"] / GIB, "read_at": 200, "ram": ram,
                "psi": {"some": 0, "full": 0}, "limits": {"some": 1, "full": 1}, "pressure": "none",
                "build_reserve": {"growth_bytes": growth * GIB, "share_percent": share,
                                  "between_steps_bytes": between * GIB, "unread_bytes": unread * GIB},
                "swap": {**SWAP_FIXTURE, "window_seconds": 600, "swap_in_window_bytes": swap_in * GIB,
                         "reserve_share_percent": swap_share},
                "swap_by": [{"name": "Swap", "kind": "total", "bytes": 3.01 * GIB},
                            {"name": "Difference", "kind": "difference", "bytes": -1.04 * GIB}],
                "walk": [{"key": "run", "name": "run", "queued": True, "used": used, "reserved": reserved},
                         {"key": "group", "name": "Group", "group": True,
                          "used": sum(cast(float, part["gib"]) for part in group_parts), "parts": group_parts}],
                "memory_status": {"code": status, "next_need_bytes": need * GIB, "check_room_bytes": free * GIB},
                "waiters": [{"key": "wait", "name": "wait", "since": 100, "need": need, "free": free, "first_in_line": True,
                             "why": "memory" if need > free else "its turn"},
                            {"key": "head", "name": "head", "since": 100, "need": need, "first_in_line": True,
                             "why": "memory" if need > head_free else "its turn",
                             "head_room": {"rows": [{}, {}, {}, {"label": "− Earlier waiters", "gib": earlier},
                                                    {"label": "= Head room", "gib": head_free}]}}],
            })

        totals = {
            "tools": "Build tools", "g-builds": "Builds", "g-free": "Free RAM", "system": "System reserved",
            "programs": "Other programs", "kernel": "Kernel", "unattributed": "Not attributed",
            "g-else": "Everything else", "cap": "Queue cap", "budget": "RAM",
        }
        result = cast(tuple[
            list[tuple[dict[str, dict[str, str]], list[bool], bool, bool, str, bool, str, str,
                       dict[str, object], dict[str, str]]],
            list[dict[str, str]],
        ], self.page_expression("""(() => {
          function render(reading) {
            elements.clear();
            const keys = [...Object.keys(TIPS), ...reading.walk.map(row => 'row:' + row.key),
              ...reading.waiters.map(row => 'wait:' + row.key), ...reading.swap_by.map((_, i) => 'swap:' + i),
              'swap-pool:builds_ci', 'swap-pool:outside'];
            const tips = Object.fromEntries(keys.map(key => [key,
              Object.fromEntries(tooltipRows(key, reading).filter(row => row.label).map(row => [row.label, row.value]))]));
            const shown = shownReading(reading);
            renderReserveStatus(shown);
            renderWalk(reading);
            $('room-why').textContent = statusLine(shown);
            const marks = RESERVES.map(([, , id]) => $(id).classes.has('short-reserve'));
            const warning = $('mac-idle-alert');
            const taken = $('taken');
            const summary = $('tv-taken').textContent + ' taken'
              + ($('taken-over').hidden ? '' : ' · ' + $('tv-over').textContent + ' over cap');
            const row = reading.walk[0];
            const capture = buildStepEvidence('row:run', reading, row, [], tooltipRows('row:run', reading), data.limits);
            const surfaces = Object.fromEntries([
              ...keys.map(key => [key, tipText(key, reading).join('\\n')]),
              // List 1086: the row memory bar is the one place that shows a run's use and reserve.
              ...reading.walk.map(row => ['bar:' + row.key,
                [shown.stepReadings.get(row).used.text, shown.stepReadings.get(row).reserve.text].join(' · ')]),
              ...[...elements].filter(([, node]) => node.textContent).map(([key, node]) => ['message:' + key, node.textContent]),
            ]);
            return [tips, marks, !warning.hidden, warning['data-tip'] === 'shortfall', warning.textContent,
              taken.classes.has('over-cap'), summary, statusLine(shown), capture.evidence.memory, surfaces];
          }
          const shown = data.readings.map(render);
          formatRamAmount = bytes => recorded(bytes) ? (bytes / GIB).toFixed(9) + ' GiB' : 'unavailable';
          const raw = data.readings.map(reading => render(structuredClone(reading)).at(-1));
          return [shown, raw];
        })()""", {"readings": readings, "limits": new_item_dialog.BUILD_EVIDENCE_LIMITS}, walk=True))
        results, raw_surfaces = result

        def tenths(text: str) -> int:
            if text in ("<0.1 GiB", "-<0.1 GiB"):
                return -1 if text.startswith("-") else 1
            return round(float(text.split()[0]) * 10)

        # The taken bar shows bare amounts (List 891), so an amount that ends the text also counts.
        amount_pattern = re.compile(r"-?<?\d+\.\d+(?= GiB| of -?<?\d+\.\d+ GiB|\Z)")

        def shown_value(text: str) -> float:
            if text in ("<0.1", "-<0.1"):
                return -0.05 if text.startswith("-") else 0.05
            return float(text)

        def assert_sum(total: str, *parts: str, subtract: tuple[str, ...] = ()) -> None:
            def value(amount: str) -> float:
                return shown_value(amount.split()[0])

            expected = sum(map(value, parts)) - sum(map(value, subtract))
            tolerance = 0.05 * sum("<" in amount for amount in (total, *parts, *subtract))
            self.assertLessEqual(abs(value(total) - expected), tolerance + 1e-9, (total, parts, subtract))

        for sample, (tips, marks, warning, warning_tip, warning_text, overage, summary, gpu,
                     evidence, surfaces) in enumerate(results):
            with self.subTest(sample=sample):
                raw = cast(dict[str, float], readings[sample]["ram"])
                short = {key: raw[f"{key}_missing_bytes"] > 0 for key in ("safety", "swap", "build")}
                self.assertEqual(marks, list(short.values()))
                self.assertEqual(warning, any(short.values()))
                self.assertEqual(warning_tip, warning)
                self.assertEqual(evidence["free_for_next_gib"], raw["room_bytes"] / GIB)
                self.assertEqual(evidence["queue_cap_gib"], readings[sample]["cap"])
                for key, title in totals.items():
                    assert_sum(tips[key][title], *(value for label, value in tips[key].items() if label != title))
                taken, cap = tips["taken"], tips["cap"]
                reserve = taken.get("+ Full reserve", taken.get("+ Build reserved", ""))
                raw_overage = (raw["build_missing_bytes"] - raw["room_bytes"]) / GIB
                expected_overage = raw_overage > 0
                self.assertEqual(overage, expected_overage)
                self.assertEqual("Over cap" in taken, expected_overage)
                cap_amount = cap["Queue cap"]
                assert_sum(taken["Taken"], taken["Builds"], reserve)
                # The user, 11-30 (List 891): the taken bar shows taken, and the over-cap callout shows the part over the cap.
                expected_summary = f"{taken['Taken'].split()[0]} taken"
                if expected_overage:
                    assert_sum(taken["Taken"], cap_amount, taken["Over cap"])
                    expected_summary += f" · {taken['Over cap'].split()[0]} over cap"
                self.assertEqual(summary, expected_summary)
                if sample == 0:
                    self.assertEqual(tips["reserved"]["= Target"], "8.1 GiB")
                room_tip = tips["room"]
                if sample in (2, 3):
                    expected_reserve = "8.0 GiB" if sample == 2 else "8.1 GiB"
                    self.assertEqual(tips["reserved"]["Build reserved"], expected_reserve)
                    self.assertEqual(tips["reserved"]["= Target"], expected_reserve)
                    self.assertEqual(room_tip["Free"], "0.0 GiB" if sample == 2 else "<0.1 GiB")
                if sample == 3:
                    segments = cast(list[dict[str, object]], evidence["segments"])
                    self.assertIn({"label": "Free", "gib": 0.01, "tone": "free", "text": "<0.1 GiB"}, segments)
                assert_sum(room_tip["Free"], room_tip["Queue cap"],
                           subtract=(room_tip["− Builds"], room_tip["− Build reserved"]))
                for key, title, input_key in (
                    ("safety", "Safety net", ""),
                    ("swap", "Swap coming back", "Swap-in"),
                    ("reserved", "Build reserved", "Room to grow"),
                ):
                    reserve_tip = tips[key]
                    raw_key = "build" if key == "reserved" else key
                    target = reserve_tip.get("= Target", reserve_tip.get("Target", reserve_tip[title]))
                    if input_key:
                        growth = tenths(reserve_tip[input_key])
                        share_tenths = round(float(reserve_tip["× Share held"].rstrip("%")) * 10)
                        basis = (growth * share_tenths + 500) // 1000 + tenths(reserve_tip.get("+ Between steps", "0"))
                        basis += tenths(reserve_tip.get("+ Unread steps", "0"))
                        self.assertLessEqual(abs(tenths(target) - basis), 1)
                    shortage = reserve_tip.get("Not covered", "0")
                    self.assertEqual("Not covered" in reserve_tip, short[raw_key])
                    if raw_key != "build":
                        system_label = "+ " + title if raw_key == "swap" else title
                        self.assertEqual(tips["system"][system_label], reserve_tip[title])
                    self.assertEqual(shortage, tips["shortfall"].get(title, tips["shortfall"].get("+ " + title, "0")))
                assert_sum(tips["shortfall"]["Shortfall"], *(value for label, value in tips["shortfall"].items()
                                                             if label != "Shortfall"))
                for key, before in raw_surfaces[sample].items():
                    after = surfaces[key]
                    with self.subTest(surface=key):
                        self.assertEqual(amount_pattern.sub("#", before), amount_pattern.sub("#", after))
                        raw_amounts = [float(amount.group()) for amount in amount_pattern.finditer(before)]
                        shown_amounts = [shown_value(amount.group()) for amount in amount_pattern.finditer(after)]
                        self.assertEqual(len(raw_amounts), len(shown_amounts))
                        amounts = list(zip(raw_amounts, shown_amounts, strict=True))
                        for raw_value, shown_value_in_text in amounts:
                            self.assertEqual(raw_value > 0, shown_value_in_text > 0)
                            self.assertEqual(raw_value < 0, shown_value_in_text < 0)
                        for raw_value, shown_value_in_text in amounts:
                            if 0 < abs(raw_value) < 0.1:
                                self.assertEqual(abs(shown_value_in_text), 0.05)
                            else:
                                self.assertLess(abs(raw_value - shown_value_in_text), 0.100000001)
                if sample == 1:
                    self.assertEqual(tips["shortfall"]["Safety net"], "<0.1 GiB")
                    self.assertEqual(tips["shortfall"]["+ Swap coming back"], "<0.1 GiB")
                if sample == 4:
                    self.assertIn("<0.1 over cap", summary)
                if sample == 5:
                    self.assertEqual(tips["reserved"]["= Target"], "8.5 GiB")
                    self.assertEqual(tips["swap"]["= Target"], "6.7 GiB")
                    self.assertIn("Build reserved holds 8.5 of 8.5 GiB.", warning_text)
                if sample in (7, 8, 9):
                    outside = tips["g-else"]
                    expected = {7: "3.1 GiB", 8: "<0.1 GiB", 9: "0.1 GiB"}
                    self.assertEqual(outside["Everything else"], expected[sample])
                    self.assertEqual(outside["+ Not attributed"], tips["unattributed"]["Not attributed"])
                self.assertFalse({"Uses", "+ Build reserved", "= In queue cap"} & set(tips["row:run"]))
                group = tips["row:group"]
                assert_sum(group["Group"], group["Editor"], group["Indexer"])
                wait, head = tips["wait:wait"], tips["wait:head"]
                waiter, head_waiter = cast(list[dict[str, object]], readings[sample]["waiters"])
                need, free = cast(float, waiter["need"]), cast(float, waiter["free"])
                head_terms = cast(dict[str, list[dict[str, object]]], head_waiter["head_room"])["rows"]
                head_free = cast(float, head_terms[-1]["gib"])
                for tip, free_for_step in ((wait, free), (head, head_free)):
                    shortage = need - free_for_step
                    self.assertEqual(tip["Waits for"], "memory" if shortage > 0 else "its turn")
                    self.assertFalse(set(tip) & set(WAIT_MEMORY_LABELS))
                    self.assertRegex(tip["Needs"], r"^<?\d+\.\d GiB$")
                gpu_reason = "A GPU test waits: another GPU test holds the GPU test slot."
                if sample % 3 != 2:
                    if need > free:
                        self.assertRegex(gpu, "^" + re.escape(gpu_reason) + r" It also needs <?\d+\.\d GiB more memory\.$")
                    else:
                        self.assertEqual(gpu, gpu_reason)

    def test_taken_counts_the_full_reserve_above_the_cap(self) -> None:
        ram = {**RAM_FIXTURE, "build_covered_bytes": 6 * GIB, "build_missing_bytes": GIB,
               "build_target_bytes": 7 * GIB, "room_bytes": 0}
        data = {"ram": ram, "cap": 13, "taken": 13}
        rows = cast(list[dict[str, object]], self.page_expression("tooltipRows('taken', data)", data))
        self.assertEqual([(row["label"], row["value"]) for row in rows], [
            ("Taken", "14.0 GiB"), ("", "Memory used or held by builds"),
            ("Builds", "7.0 GiB"), ("+ Full reserve", "7.0 GiB"),
            ("Queue cap", "13.0 GiB"), ("Over cap", "1.0 GiB")])
        fields = {str(row["label"]): float(str(row["value"]).split()[0])
                  for row in rows if str(row["value"]).endswith(" GiB")}
        self.assertEqual(fields["Taken"], fields["Builds"] + fields["+ Full reserve"])
        self.assertEqual(fields["Over cap"], fields["Taken"] - fields["Queue cap"])
        self.assertEqual(self.page_expression("tipText('reserved', data)[0]", data), "Build reserved  6.0 GiB")

    def test_swap_tooltip_uses_the_feed_share_before_the_target(self) -> None:
        for share in (20, 65, None):
            swap = {**SWAP_FIXTURE}
            if share is None:
                del swap["reserve_share_percent"]
            else:
                swap["reserve_share_percent"] = share
            with self.subTest(share=share):
                rows = cast(list[dict[str, object]], self.page_expression("tooltipRows('swap',data)", {"swap": swap,
                    "ram": {**RAM_FIXTURE, "swap_target_bytes": 3 * GIB, "swap_missing_bytes": GIB}}))
                labels = [row["label"] for row in rows]
                if share is None:
                    self.assertNotIn("Share held", labels)
                else:
                    self.assertEqual(rows[labels.index("Share held")]["value"], f"{share:.1f}%")
                    self.assertLess(labels.index("Share held"), labels.index("Target"))

    def test_a_small_reserve_shortage_uses_the_small_amount_label(self) -> None:
        for missing in (20 * MIB, round(0.01 * GIB), round(0.002 * GIB)):
            with self.subTest(missing=missing):
                ram = {**RAM_FIXTURE, "build_covered_bytes": 0, "build_target_bytes": missing,
                       "build_missing_bytes": missing, "shortfall_bytes": missing}
                shown = self.page_expression(
                    "[reserveAlert(shownReading(data)), tipText('reserved',data)[1], tipText('shortfall',data)[0], "
                    + "capUnavailableNote(shownReading(data)).split('; ').at(-1)]",
                    {"cap": None, "ram": ram})
                self.assertEqual(shown, [
                    "Free RAM is short by <0.1 GiB. Build reserved holds 0.0 of <0.1 GiB.",
                    "Held for running builds to grow into\nTarget  <0.1 GiB\nNot covered  <0.1 GiB",
                    "Shortfall  <0.1 GiB",
                    "shortfall <0.1 GiB",
                ])

    def test_reserve_tooltips_show_the_basis_of_each_target(self) -> None:
        # The user, 11-17: the swap tooltip shows the swap-in it takes a share of; build reserved shows its share of growth.
        swap = {**SWAP_FIXTURE, "reserve_share_percent": 20, "window_seconds": 600, "swap_in_window_bytes": 3 * GIB}
        # The fixture gives each reserve a complete reading.
        ram = {**RAM_FIXTURE, "swap_target_bytes": 3 * GIB * 20 // 100, "swap_covered_bytes": 3 * GIB * 20 // 100,
               "build_target_bytes": 10 * GIB, "build_covered_bytes": 10 * GIB}
        for basis, expected in (
            ({"growth_bytes": 10 * GIB, "share_percent": 80, "between_steps_bytes": 2 * GIB, "unread_bytes": 0},
             [("Room to grow", "10.0 GiB"), ("× Share held", "80.0%"), ("+ Between steps", "2.0 GiB"), ("= Target", "10.0 GiB")]),
            ({"growth_bytes": 5 * GIB, "share_percent": 80, "between_steps_bytes": 0, "unread_bytes": 6 * GIB},
             [("Room to grow", "5.0 GiB"), ("× Share held", "80.0%"), ("+ Unread steps", "6.0 GiB"),
              ("= Target", "10.0 GiB")]),
        ):
            with self.subTest(basis=basis):
                rows = cast(list[dict[str, object]], self.page_expression(
                    "tooltipRows('reserved', data)", {"ram": ram, "build_reserve": basis}))
                self.assertEqual([(row["label"], row["value"]) for row in rows[2:]], expected)
        rows = cast(list[dict[str, object]], self.page_expression("tooltipRows('swap', data)", {"ram": ram, "swap": swap}))
        self.assertEqual([(row["label"], row["value"]) for row in rows[2:]],
                         [("Lookback", "10m"), ("Swap-in", "3.0 GiB"), ("× Share held", "20.0%"), ("= Target", "0.6 GiB")])
        no_target = cast(list[dict[str, object]], self.page_expression("tooltipRows('reserved', data)", {
            "ram": {**RAM_FIXTURE, "build_target_bytes": 0, "build_covered_bytes": 0},
            "build_reserve": {"growth_bytes": 0, "share_percent": 80, "between_steps_bytes": 0, "unread_bytes": 0}}))
        self.assertEqual(len(no_target), 2)
        self.assertEqual(self.page_expression("reserveAlert(shownReading(data))", {}), "")

    def test_reserve_targets_appear_only_above_the_covered_amount(self) -> None:
        for key, reserve, title in (("reserved", "build", "Build reserved"),
                                    ("safety", "safety", "Safety net"),
                                    ("swap", "swap", "Swap coming back"),
                                    ("swap-pool:outside", "swap", "Outside builds and CI")):
            for target in (2 * GIB, 3 * GIB):
                with self.subTest(key=key, target=target):
                    data = {"ram": {**RAM_FIXTURE, f"{reserve}_covered_bytes": 2 * GIB,
                                    f"{reserve}_target_bytes": target,
                                    f"{reserve}_missing_bytes": target - 2 * GIB}}
                    rows = cast(list[dict[str, object]], self.page_expression(f"tooltipRows('{key}',data)", data))
                    fields = {row["label"]: row["value"] for row in rows}
                    self.assertEqual(fields[title], "2.0 GiB")
                    if key == "swap":
                        self.assertEqual(fields["Share held"], "50.0%")
                    if target == 2 * GIB:
                        self.assertNotIn("Target", fields)
                    else:
                        self.assertEqual(fields["Target"], "3.0 GiB")
                        self.assertNotEqual(fields["Target"], fields[title])

    def test_swap_pool_uses_the_covered_legend_amount_and_names_the_target(self) -> None:
        data = {"ram": {**RAM_FIXTURE, "swap_covered_bytes": GIB, "swap_target_bytes": 2 * GIB, "swap_missing_bytes": GIB}}
        rows = cast(list[dict[str, object]], self.page_expression("tooltipRows('swap-pool:outside', data)", data))
        fields = {row["label"]: row["value"] for row in rows}
        self.assertEqual(fields["Swap coming back"], "1.0 GiB")
        self.assertEqual(fields["Target"], "2.0 GiB")

    def test_equal_group_members_keep_their_process_identity(self) -> None:
        data = {"read_at": 220, "walk": [{"name": "Codex servers", "group": "codex", "used": 0.4,
            "about": "These processes serve Codex sessions",
            "parts": [{"who": "codex", "pid": pid, "started_at": 100, "gib": 0.2} for pid in (123, 456)]}]}
        html = str(self.page_expression("tooltipHtml('row:fixture-run-0', data)", data, walk=True))
        root = ElementTree.fromstring(html)
        self.assertEqual(root.findtext("dd[@class='caption']"), "These processes serve Codex sessions")
        self.assertEqual([cell.text for cell in root.findall("dt")][2:], ["codex · 123 · 2m", "codex · 456 · 2m"])
        self.assertEqual([cell.text for cell in root.findall("dd")][3:], ["0.2 GiB", "0.2 GiB"])

    def test_a_hidden_console_frame_reads_nothing_until_the_console_shows_it(self) -> None:
        html = Path(memory_feed.__file__).with_name("memory_live.html").read_text()
        loop = "const queueMoveWaits = () => false;\n" + html[(start := html.index("const consoleHidden =")):html.index("</script>", start)]
        javascript = """
const calls = [];
const listeners = [];
const parent = {name: "console"};
const location = {origin: "http://natedev:8080", pathname: "/memory_live.html"};
const window = {frameElement: JSON.parse(process.argv[1])};
const SECONDS = 5;
const fetch = url => { calls.push(String(url).split("?")[0]); return new Promise(() => {}); };
const setInterval = () => 0, clearInterval = () => {}, setTimeout = () => 0, clearTimeout = () => {};
const performance = {now:()=>0,getEntriesByType:()=>[]};
const document = {visibilityState:'visible',querySelector:()=>null,addEventListener:()=>{}};
const addEventListener = (kind, handler) => { listeners.push(handler); };
window.addEventListener = addEventListener;
const listener = event => listeners.forEach(run=>run(event));
""" + page_frame.REFRESH_SCRIPT + loop + """
const loaded = calls.length;
listener({source: {}, origin: location.origin, data: "console-shown"});
listener({source: parent, origin: "http://other", data: "console-shown"});
const foreign = calls.length;
if (window.frameElement) window.frameElement.hidden = false;
listener({source: parent, origin: location.origin, data: "console-shown"});
process.stdout.write(JSON.stringify([loaded, foreign, calls.length, calls.slice(0, 2)]));
"""
        executable = test_memory_feed.node_executable()
        reads = ["memory.json", "/memory_live.html"]
        for frame, expected in (("null", [2, 2, 4, reads]), ('{"hidden": false}', [2, 2, 4, reads]),
                                ('{"hidden": true}', [0, 0, 2, reads])):
            with self.subTest(frame=frame):
                result = subprocess.run([executable, "-e", javascript, frame], text=True, capture_output=True,
                    timeout=test_hang_guard.TEST_HANG_GUARD_SECS, check=False)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(json.loads(result.stdout), expected)

    def test_page_reload_compares_the_loaded_page_on_start_and_on_visibility(self) -> None:
        html = Path(memory_feed.__file__).with_name("memory_live.html").read_text()
        loop = "const queueMoveWaits = () => false;\n" + html[(start := html.index("const consoleHidden =")):html.index("</script>", start)]
        javascript = """
const [initial, shown] = JSON.parse(process.argv[1]);
let stamp = initial, reloads = 0;
const document = {visibilityState: "hidden", querySelector: selector =>
  selector === 'meta[name="builds-page-version"]' ? {content: "v1"} : null};
const location = {pathname: "/memory_live.html", reload: () => { reloads++; }};
const window = {frameElement: null};
const visibility = [];
document.addEventListener = (kind, handler) => { if (kind === "visibilitychange") visibility.push(handler); };
const addEventListener = () => {};
const page = {refresh() {}};
const createPageRefresh = () => page;
const setInterval = () => 0;
const fetch = async () => {
  const version = stamp;
  return {ok: true, headers: {get: name => name === "X-Builds-Page-Version" ? version : null}};
};
""" + loop + """
async function check() {
  await Promise.resolve();
  const atStart = reloads;
  stamp = shown;
  document.visibilityState = "visible";
  for (const handler of visibility) handler();
  await Promise.resolve();
  const atVisibility = reloads;
  await reloadWhenPageChanges();
  process.stdout.write(JSON.stringify([atStart, atVisibility, reloads]));
}
void check();
"""
        executable = test_memory_feed.node_executable()
        current, changed = "v1", "v2"
        for initial, shown, expected in ((current, current, [0, 0, 0]), (current, changed, [0, 1, 1]),
                                         (changed, changed, [1, 1, 1]), (None, current, [0, 0, 0])):
            with self.subTest(initial=initial, shown=shown):
                result = subprocess.run([executable, "-e", javascript, json.dumps([initial, shown])],
                    text=True, capture_output=True,
                    timeout=test_hang_guard.TEST_HANG_GUARD_SECS, check=False)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(json.loads(result.stdout), expected)

    def test_space_pauses_every_read_and_space_again_resumes(self) -> None:
        html = Path(memory_feed.__file__).with_name("memory_live.html").read_text()
        self.assertIn('<div class="paused-badge" id="paused" role="status" hidden>', html)
        loop = "const queueMoveWaits = () => false;\n" + html[(start := html.index("const consoleHidden =")):html.index("</script>", start)]
        text_fields = html[html.index("const textFieldTypes ="):html.index("function captureReportView(")]
        javascript = """
const calls = [];
const handlers = {};
const parent = {name: "console"};
const location = {origin: "http://natedev:8080", pathname: "/memory_live.html"};
const window = {frameElement: null};
const SECONDS = 5;
const fetch = url => { calls.push(String(url).split("?")[0]); return new Promise(() => {}); };
const setInterval = () => 0, clearInterval = () => {}, setTimeout = () => 0, clearTimeout = () => {};
const performance = {now:()=>0,getEntriesByType:()=>[]};
const parts = {};
const line = {dataset:{statusOptions:'{}'},querySelectorAll:()=>[],querySelector:selector=>
  parts[selector] ||= {hidden:false,textContent:'',classList:{toggle(){}}}};
const outside = {closest: () => null};
const document = {visibilityState:'visible',querySelector:()=>line,
  activeElement:outside,hasFocus:()=>true,addEventListener:()=>{}};
const badge = {hidden: true};
const $ = () => badge;
const listeners = {};
const addEventListener = (kind, handler) => {
  (listeners[kind] ||= []).push(handler);
  handlers[kind] = event => listeners[kind].forEach(run=>run(event));
};
window.addEventListener = addEventListener;
""" + page_frame.REFRESH_SCRIPT + text_fields + loop + """
const steps = [];
const record = label => steps.push([label, calls.length, badge.hidden]);
const press = (target, extra) => handlers.keydown({code: "Space", repeat: false, target, preventDefault() {}, ...extra});
record("loaded");
press(outside, {});
tick();
reloadWhenPageChanges();
record("paused");
if (line.dataset.state !== "Paused") throw new Error("Space must set the shared status to Paused.");
if (parts['[data-status-reason]'].textContent !== "Press space to resume.")
  throw new Error("The shared status must show the pause reason.");
const typed = [];
press({closest: selector => { typed.push(selector); return {}; }}, {});
press(outside, {repeat: true});
press(outside, {ctrlKey: true});
record("ignored");
if (line.dataset.state !== "Paused") throw new Error("A control must keep the shared status Paused.");
handlers.message({source: {}, origin: location.origin, data: "console-space"});
record("foreign");
handlers.message({source: parent, origin: location.origin, data: "console-space"});
record("resumed");
if (line.dataset.state === "Paused") throw new Error("Resume must clear the shared pause status.");
steps.push(typed);
process.stdout.write(JSON.stringify(steps));
"""
        executable = test_memory_feed.node_executable()
        result = subprocess.run([executable, "-e", javascript], text=True, capture_output=True,
            timeout=test_hang_guard.TEST_HANG_GUARD_SECS, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout), [["loaded", 2, True], ["paused", 2, False],
            ["ignored", 2, False], ["foreign", 2, False], ["resumed", 4, True],
            ["input, textarea, select, button, summary, [contenteditable]"]])

    def test_open_aws_day_refreshes_its_unit_color_with_the_same_report(self) -> None:
        result = self.page_expression("(()=>{" + self.role_setup() + r"""
            const day = data.days[0].day;
            awsCostReport = data;
            const periods = awsPeriods("day", data.days);
            awsCostGroups = {groups:{day:periods}, largest:{day:1000}};
            awsCostOpen.get("day").set(periods[0].id, true);
            awsRunViews.set(day, {groupBy:"none", openGroups:new Set()});
            renderAwsHistory();
            const colors = () => {
              const rendered = $("aws-history-rows").innerHTML;
              return [
                rendered.match(/color:(#[a-f0-9]+)">Unit<\/span>/)?.[1],
                rendered.match(/--role-label-color:(#[a-f0-9]+)">Unit<\/button>/)?.[1],
                rendered.includes('data-aws-group-by="none" aria-pressed="true"'),
              ];
            };
            const before = colors();
            const names = window.staffNames, unit = names.roleLabels.unit;
            refreshBuildStaffNames({staff_names:names.values, report_version:"same-report",
              role_labels:{...names.roleLabels, unit:{css:"#123456", opening:unit.opening.replace(unit.css,"#123456")}}});
            const after = colors();
            refreshBuildStaffNames({staff_names:names.values, report_version:"same-report", role_labels:{}});
            return [before, after, colors()];
            })()""", aws_cost_fixture(), walk=True, history=True)
        self.assertEqual(result, [["#ffaf02", "#ffaf02", True], ["#123456", "#123456", True], [None, None, True]])

    def test_open_aws_day_refreshes_staff_names_with_the_same_report(self) -> None:
        result = self.page_expression("(()=>{" + self.role_setup() + r"""
            const day = data.days[0];
            awsCostReport = data;
            const periods = awsPeriods("day", data.days);
            awsCostGroups = {groups:{day:periods}, largest:{day:1000}};
            awsCostOpen.get("day").set(periods[0].id, true);
            awsRunViews.set(day.day, {groupBy:"none", openGroups:new Set()});
            const names = window.staffNames, values = names.values;
            renderAwsHistory();
            const color = () => $("aws-history-rows").innerHTML.match(/color:(#[a-f0-9]+)">report<\/span>/)?.[1];
            const before = color();
            const changed = {...values, report:values.report.replace("role.unit-director", "role.showrunner")
              .replace("#ffaf02", "#a379fd")};
            refreshBuildStaffNames({staff_names:changed, report_version:"same-report"});
            const after = color();
            const {report, ...remaining} = changed;
            refreshBuildStaffNames({staff_names:remaining, report_version:"same-report"});
            return [before, after, color(), $("aws-history-rows").innerHTML.includes(">report</td>")];
            })()""", aws_cost_fixture(), walk=True, history=True)
        self.assertEqual(result, ["#ffaf02", "#a379fd", None, True])

    def aws_focus_probe(self, probe: str) -> str:
        chrome = shutil.which("google-chrome")
        if chrome is None:
            self.skipTest("Chrome is required for the AWS focus check.")
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        page_reading = fixture.guest_gate_page()
        script = self.role_setup() + """
const reading = __READING__, costs = __COSTS__;
costs.days[1].runs_list[0].unit = "report";
const labels = staffNames.roleLabels;
render({...reading, staff_names:staffNames.values, role_labels:labels});
renderReport({kind:"IndexUnavailable", aws_costs:costs});
for (const day of costs.days.slice(0, 2)) awsCostOpen.get("day").set("day-" + day.day, true);
renderAwsHistory();
""".replace("__READING__", memory_feed.page_json(page_reading)).replace("__COSTS__", json.dumps(aws_cost_fixture()))
        with tempfile.TemporaryDirectory(prefix="aws-color-focus-") as folder:
            page = Path(folder) / PAGE_NAME
            document = memory_feed.page_document(0).replace("</body>",
                '<output id="result"></output><script>' + script + probe + '</script></body>')
            _ = page.write_text(document, encoding="utf-8")
            result = chrome_page_dom(chrome, page.as_uri(), (1440, 900))
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.partition('<output id="result">')[2].partition("</output>")[0]

    def test_aws_color_refresh_keeps_focus_on_the_same_day_group_button(self) -> None:
        output = self.aws_focus_probe("""
const buttons = () => [...document.querySelectorAll('[data-aws-group-by="unit"]')];
const original = buttons()[1];
const unit = labels.unit;
original.focus();
const focusedBefore = document.activeElement === original;
render({...reading, staff_names:staffNames.values, role_labels:{...labels,
  unit:{css:"#123456", opening:unit.opening.replace(unit.css,"#123456")}}});
const current = buttons()[1];
document.querySelector('#result').textContent = JSON.stringify([
  buttons().length, focusedBefore, current !== original, document.activeElement === current,
  current.style.getPropertyValue("--role-label-color"),
]);
""")
        self.assertEqual(output, '[2,true,true,true,"#123456"]')

    def test_a_long_test_name_breaks_only_after_a_separator(self) -> None:
        """bob, 11-30 (List 937): a Top 3 costs name breaks after "::" or "_", never inside a word."""
        self.assertEqual(self.page_expression("breakableName('a::b_<c> d_')", {}, walk=True),
                         "a::<wbr>b_<wbr>&lt;c&gt; d_")
        chrome = shutil.which("google-chrome")
        if chrome is None:
            self.skipTest("Chrome is required for the name break check.")
        name = ("scripts.build_queue.test_memory_hover::MemoryHoverTests::"
                + "test_a_long_test_name_breaks_only_after_a_separator_in_the_top_costs_dialog")
        script = """
const row = document.createElement('p'); row.className = 'report-top-row'; row.style.width = '240px';
row.innerHTML = `<span class="action">${breakableName(__NAME__)}</span>`;
document.body.append(row);
const lines = node => { const range = document.createRange(); range.selectNodeContents(node);
  return new Set([...range.getClientRects()].map(rect => Math.round(rect.top))).size; };
const parts = [...row.querySelector('.action').childNodes].filter(node => node.nodeType === Node.TEXT_NODE);
document.querySelector('#result').textContent = JSON.stringify([parts.map(lines), lines(row.querySelector('.action'))]);
""".replace("__NAME__", json.dumps(name))
        with tempfile.TemporaryDirectory(prefix="report-name-break-") as folder:
            page = Path(folder) / PAGE_NAME
            document = memory_feed.page_document(0).replace("</body>",
                '<output id="result"></output><script>' + script + '</script></body>')
            _ = page.write_text(document, encoding="utf-8")
            result = chrome_page_dom(chrome, page.as_uri(), (1440, 900))
        self.assertEqual(result.returncode, 0, result.stderr)
        output = result.stdout.partition('<output id="result">')[2].partition("</output>")[0]
        reading = cast(list[object], json.loads(output))
        parts, total = cast(list[int], reading[0]), cast(int, reading[1])
        # Each part between two separators stays on one line, and the name takes more than one line.
        self.assertEqual(len(parts), name.count("::") + name.count("_") + 1)
        self.assertEqual(set(parts), {1})
        self.assertGreater(total, 1)

    def test_aws_staff_refresh_keeps_focus_on_controls_in_an_open_day(self) -> None:
        output = self.aws_focus_probe("""
const date = costs.days[1].day;
const day = () => document.querySelector(`[data-aws-day="${date}"]`);
day().querySelector('tr[data-aws-group] button').click();
const names = staffNames.values;
const changed = {...names, report:names.report.replace('#ffaf02', '#123456')};
const controls = ['[data-aws-csv]', 'tr[data-aws-group] button', '.aws-group-scroll', '.aws-run-scroll'];
const results = controls.map((selector, index) => {
  const original = day().querySelector(selector);
  original.focus();
  const focused = document.activeElement === original;
  render({...reading, staff_names:index % 2 ? names : changed, role_labels:labels});
  const current = day().querySelector(selector);
  return [focused, current !== original, document.activeElement === current];
});
document.querySelector('#result').textContent = JSON.stringify(results);
""")
        self.assertEqual(json.loads(output), [[True, True, True]] * 4)

    def test_aws_bill_period_rounds_exact_charges_once(self) -> None:
        result = self.page_expression("""(() => {
          const category = (name, amount_usd) => ({name, detail:"charge",
            parts:[{name, location:"here", amount_usd}]});
          const period = (values, disk) => {
            const bills = values.map((value,i) => ({amount_usd:(Number(value) + (i ? 0 : disk)).toFixed(2),
              categories:[category("Machines", value), ...(!i && disk ? [category("Disks","0.01")] : [])]}));
            const groups = awsBillGroups(bills);
            const html = awsBillCategories(bills, new Set(groups.map(group => group.key)), bills.length);
            return [groups.map(group => group.cents), html.split('Total</td><td class="num">')[1].split("<")[0]];
          };
          return [period(["0.006","0.006","-0.012"],0), period(["1.006","1.006","-2.012"],0),
            period(Array(3).fill("1.004"),0.01), period(Array(7).fill("1.004"),0),
            period(Array(3).fill("0.014"),0), period(Array(7).fill("-1.004"),0)];
        })()""", {}, walk=True)
        self.assertEqual(result, [[[0], "$0.00"], [[0], "$0.00"], [[301, 1], "$3.02"],
                                  [[703], "$7.03"], [[4], "$0.04"], [[-703], "$-7.03"]])

    def test_aws_bill_half_cents_match_python_and_expanded_charges(self) -> None:
        from decimal import Decimal
        from scripts.aws_target import ledger
        from scripts.build_queue import aws_bill_categories

        for raw, count, daily, period in (("0.025", 28, "0.03", 70), ("-0.025", 28, "-0.03", -70),
                                          ("0.125", 7, "0.13", 88), ("1.005", 1, "1.01", 101)):
            with self.subTest(raw=raw):
                usd = Decimal(raw)
                bill = ledger.ChargeRead("2026-11-01", 86400, 0, 86400, usd, usd, Decimal(0),
                                         (ledger.UsageTypeCost("USE2-EBS:Disk", usd),))
                day = aws_bill_categories.category_day(bill)
                self.assertEqual(day["categories"][0]["amount_usd"], raw)
                self.assertEqual(day["amount_usd"], raw)
                shown = self.page_expression("awsAmount(awsSum([data]))",
                                             {"state": "final", "runs": 0, "amount_usd": aws_bill_categories.history_amount(usd)}, walk=True)
                self.assertEqual(shown, "$" + daily)
                result = self.page_expression("""(() => {
                  const measure = n => {
                    const [group] = awsBillGroups(Array(n).fill(data.bill));
                    return [group.cents, [...group.parts.values()][0].cents];
                  };
                  return [measure(1), measure(data.count)];
                })()""", {"bill": day, "count": count}, walk=True)
                self.assertEqual(result, [[int(Decimal(daily) * 100)] * 2, [period, period]])

    def test_aws_bill_bars_history_and_total_agree_when_rounded_days_do_not(self) -> None:
        from decimal import Decimal
        from scripts.build_queue import aws_bill_categories

        days: list[dict[str, object]] = []
        bills: dict[str, dict[str, object]] = {}
        for date in ("2026-11-03", "2026-11-02", "2026-11-01"):
            # Three rounded days add up to $3.00. The exact sum is 3.012.
            bills[date] = {"state": "final", "amount_usd": "1.004", "categories": [
                {"name": "Disks", "detail": "charge", "amount_usd": "1.004",
                 "parts": [{"name": "EBS:Disk", "location": "us-east-1", "amount_usd": "1.004"}]}]}
            days.append({"day": date, "state": "final", "runs": 0, "amount_usd": aws_bill_categories.history_amount(Decimal("1.004"))})
        shown = cast(list[str], self.page_expression("""["month","year"].flatMap(period => {
          const [row] = awsPeriods(period, data.days);
          return [awsAmount(row), awsPeriodDetail(row, data.bills, awsNewPeriodView())];
        })""", {"days": days, "bills": bills}, walk=True, history=True))
        month, month_detail, year, year_detail = shown
        self.assertEqual((month, year), ("$3.01", "$3.01"))
        for detail in (month_detail, year_detail):
            self.assertIn('Total</td><td class="num">$3.01', detail)
        self.assertIn("2026-11-02 · $1.00", month_detail)
        self.assertIn("November 2026 · $3.01", year_detail)

    def test_aws_bill_total_is_the_row_sum_and_the_estimate_has_its_own_line(self) -> None:
        low, day, month = cast(list[str], self.page_expression("""(() => {
          const bill = {state:"final", amount_usd:"12.00", categories:[{name:"Disks", detail:"charge",
            parts:[{name:"EBS:Disk", location:"us-east-1", amount_usd:"12.00"}]}]};
          const day = {day:"2026-11-01", state:"estimate", runs:0, amount_usd:"12.18"};
          const days = [day, {...day, day:"2026-11-02", amount_usd:"4.00"}];
          const view = {groupBy:"bill", openGroups:new Set()};
          return [awsDayRuns({...day, amount_usd:"4.00"}, view, bill), awsDayRuns(day, view, bill),
            awsPeriodDetail(awsPeriods("month", days)[0], {[day.day]:bill}, awsNewPeriodView())];
        })()""", {}, walk=True, history=True))
        for table, estimate in ((low, None), (day, "~$0.18"), (month, "~$4.18")):
            self.assertIn('Disks</button></td><td class="num">$12.00</td><td class="num">100.0%</td>', table)
            self.assertIn('Total</td><td class="num">$12.00</td><td class="num">100%</td>', table)
            if estimate is None:
                self.assertNotIn("Not in the AWS bill yet", table)
            else:
                self.assertIn(f'Not in the AWS bill yet, estimate</td><td class="num">{estimate}</td>', table)

    def test_aws_bill_small_charges_add_up_to_the_total(self) -> None:
        result = self.page_expression("""(() => {
          const categories = ["Machines","Disks"].map(name => ({name, detail:"charge",
            parts:[{name, location:"here", amount_usd:"0.004"}]}));
          const bills = Array(28).fill({categories, amount_usd:"0.008"});
          const days = Array(28).fill({amount_usd:"0.01", state:"final", runs:0});
          const groups = awsBillGroups(bills);
          const html = awsBillCategories(bills, new Set(groups.map(group => group.key)), 28, awsSum(days));
          return [groups.map(group => group.cents), html];
        })()""", {}, walk=True)
        cents, html = cast(tuple[list[int], str], result)
        self.assertEqual(cents, [11, 11])
        self.assertEqual(html.count("$0.11"), 4)
        self.assertIn('Total</td><td class="num">$0.22', html)
        self.assertNotIn("Not in the AWS bill yet", html)
        self.assertNotIn("adjustment", html)

    def test_aws_bill_unknown_charges_expand_separately(self) -> None:
        result = self.page_expression("""(() => {
          const categories = ["Alarm","Dashboard"].map(usage => ({name:"AmazonCloudWatch", usage,
            detail:"charge", parts:[{name:usage, location:"here", amount_usd:"1.00"}]}));
          const bills = [{categories, amount_usd:"2.00"}];
          const groups = awsBillGroups(bills);
          const html = awsBillCategories(bills, new Set([groups[0].key]));
          return [groups.length, html.includes(">Alarm<"), html.includes(">Dashboard<")];
        })()""", {}, walk=True)
        self.assertEqual(result, [2, True, False])

    def test_aws_bill_chart_draws_credits_below_zero(self) -> None:
        chart = cast(str, self.page_expression("""(() => {
          const row = awsPeriods("week", data.days)[0];
          return awsBillChart(row, {[row.days[0].day]:{amount_usd:"-5.00"},
                                    [row.days[1].day]:{amount_usd:"1.00"}});
        })()""", aws_cost_fixture(), walk=True, history=True))
        self.assertIn("highest day $1.00", chart)
        self.assertIn('class="aws-credit"', chart)
        self.assertIn("--aws-bill-zero:16.666", chart)

    def test_aws_bill_rounding_keeps_charge_signs_and_the_total(self) -> None:
        result = self.page_expression("""(() => {
          const categories = ["0.006","0.006","-0.012"].map((amount_usd,i) => ({name:String(i),
            detail:"charge", parts:[{name:String(i), location:"here", amount_usd}]}));
          const bills = [{categories, amount_usd:"0.00"}];
          return [awsBillGroups(bills).map(row => row.cents), awsBillCategories(bills, new Set())];
        })()""", {}, walk=True)
        cents, html = cast(tuple[list[int], str], result)
        self.assertEqual(cents, [1, 1, -1])
        self.assertIn('Total</td><td class="num">$0.00', html)

    def test_aws_bill_categories_show_saved_amounts_and_calendar_bars(self) -> None:
        day, week, month, year = cast(list[str], self.page_expression("""(() => {
          const bill = data.bill_days["2026-11-17"];
          const day = {...data.days[2], state:"estimate"};
          const view = {groupBy:"bill", openGroups:new Set()};
          return [awsDayDetail(day, data.price_day, view, null, bill),
            ...["week","month","year"].map(period =>
              awsPeriodDetail(awsPeriods(period, data.days)[0], data.bill_days, awsNewPeriodView()))];
        })()""", aws_cost_fixture(), walk=True, history=True))
        self.assertIn("Billed, not final", day)
        self.assertIn('Total</td><td class="num">$2.53', day)
        self.assertNotIn("Not in the AWS bill yet", day)
        self.assertNotIn("no amount", day)
        for detail, bars in ((week, 7), (month, 30), (year, 12)):
            self.assertEqual(detail.count('class="aws-bill-slot"'), bars)
            self.assertIn("Bill categories", detail)
            self.assertIn('Total</td><td class="num">$5.59', detail)
            self.assertIn('Not in the AWS bill yet, estimate</td><td class="num">~$', detail)
        self.assertIn("2026-11-17 · $2.53", week)
        self.assertIn("November 2026 · $5.59", year)

    def test_aws_cost_breakdowns_use_bill_day_states_and_recorded_job_and_unit_names(self) -> None:
        estimate, units, billed, no_attempt, older, zero = cast(list[str], self.page_expression(
            "[awsDayDetail(data.days[0], data.price_day, {groupBy:'job', openGroups:new Set(['[\"hana\"]'])}),"
            + " awsDayRuns(data.days[0], {groupBy:'unit', openGroups:new Set()}),"
            + " awsDayDetail(data.days[2], data.price_day),"
            + """ awsDayDetail(data.days[12], data.price_day, {groupBy:'job', openGroups:new Set(['["hana"]'])}),"""
            + " awsDayDetail(data.days[16], data.price_day), awsDayDetail(data.days[17], data.price_day)]",
            aws_cost_fixture(), walk=True))
        for words in ("Hana check and lint", "integrate", "For one run", "Run time", "Group by", "Download CSV",
                      "us-east-1", "c7i.8xlarge", "Spot", "newest AWS amount (Nov 17)", "~$5.25", "~$1.27"):
            self.assertIn(words, estimate)
        self.assertIn('test nightly</button></td><td class="num">1</td><td class="num">9m</td>', estimate)
        self.assertIn("<td class=\"num\">~$1.52</td><td class=\"num\">~$0.018</td>", estimate)
        self.assertIn('Hana check and lint</button></td><td class="num">7</td><td class="num">21s</td>'
                      + '<td class="num">~$0.78</td><td class="num">—</td>', estimate)
        self.assertRegex(estimate, r'Hana machine with no run</td>(?:<td></td>)*<td class="num">2h 22m</td><td class="num">~\$0\.30</td>')
        self.assertRegex(estimate, r'Total</td><td class="num">193</td><td class="num">1d 5h</td>')
        self.assertIn('Unit not recorded</button><span class="aws-dim aws-hint">Run records before this release have no unit.',
                      units)
        self.assertIn('Hana machine with no run</td><td class="num">—</td><td class="num">2h 22m</td>'
                      + '<td class="num">~$0.30</td>', units)
        self.assertRegex(units, r'Costs with no run.*<td class="num">~\$1\.27</td>')
        self.assertIn("Job not recorded", billed)
        self.assertNotIn("Our estimate before the AWS amount", billed)
        self.assertNotIn("Start (Eastern)", billed)
        self.assertIn('Hana check and lint</button></td><td class="num">—</td><td class="num">—</td>', no_attempt)
        self.assertRegex(no_attempt, r'Hana machine with no run</td>.*<td class="num">—</td>.*\$1\.03</td>')
        self.assertRegex(no_attempt, r'Compute with no run record</td>.*\$4\.24</td>')
        self.assertRegex(no_attempt, r'Costs with no run.*<td class="num">\$1\.60</td>')
        self.assertNotIn("with no run", zero)
        self.assertIn("AWS has no amount for this day yet.", older)
        for detail in (estimate, billed, older):
            self.assertNotRegex(detail, r"(?i)\bgate\b|targeted test")

    def test_aws_cost_day_with_no_unit_leaves_out_the_unit_column_and_names_the_first_unit_day(self) -> None:
        first, no_first, no_unit, no_unit_job, unit_day, no_record = cast(list[str], self.page_expression(
            "[awsFirstUnitDay(data.days), awsFirstUnitDay(data.days.slice(1)),"
            + " awsDayDetail(data.days[2], data.price_day, {groupBy:'none', openGroups:new Set()}, '2026-11-19'),"
            + """ awsDayRuns(data.days[2], {groupBy:'job', openGroups:new Set(['["job",null]'])}),"""
            + " awsDayDetail(data.days[0], data.price_day, {groupBy:'none', openGroups:new Set()}, '2026-11-19'),"
            + " awsDayDetail(data.days[2], data.price_day, undefined, null)]",
            aws_cost_fixture(), walk=True))
        hana_only, no_run, no_run_no_first = cast(list[str], self.page_expression(
            "[awsDayDetail({...data.days[0], day:'2026-11-20', runs_list:data.days[0].runs_list.filter(run => run.kind === 'hana')},"
            + " data.price_day, undefined, '2026-11-19'),"
            + " awsDayDetail({...data.days[2], day:'2026-11-21', runs:0, runs_list:[]}, data.price_day, undefined, '2026-11-19'),"
            + " awsDayDetail({...data.days[2], runs:0, runs_list:[]}, data.price_day, undefined, null)]",
            aws_cost_fixture(), walk=True))
        self.assertEqual((first, no_first), ("2026-11-19", None))
        for detail in (no_unit, no_unit_job):
            self.assertNotIn(">Unit</th>", detail)
            self.assertNotIn("Unit not recorded", detail)
            # Each run row has one cell for each header.
            table = detail[detail.index('<table class="aws-table"><thead>', detail.index("aws-run-scroll")):]
            row = table[table.index("<tbody>"):table.index("</tr>", table.index("<tbody>"))]
            self.assertEqual(row.count("<td"), table[:table.index("</thead>")].count("<th "))
        self.assertNotIn('data-aws-group-by="unit"', no_unit)
        self.assertIn('<p class="aws-note aws-unit-note">Runs before Thu Nov 19 have no unit record.</p>', no_unit)
        self.assertIn(">Unit</th>", unit_day)
        self.assertIn('data-aws-group-by="unit"', unit_day)
        self.assertNotIn("no unit record", unit_day)
        self.assertIn('<p class="aws-note aws-unit-note">Runs have no unit record.</p>', no_record)
        # A Hana-only day and a day with no run have no unit line.
        for detail in (hana_only, no_run, no_run_no_first):
            self.assertNotIn("aws-unit-note", detail)

    def test_aws_cost_hana_idle_row_shows_the_machine_time_with_no_run(self) -> None:
        details = cast(list[str], self.page_expression(
            "[data.days[0], data.days[12], {...data.days[12], hana:{...data.days[12].hana, idle_seconds:3521}}]"
            + """.map(day => awsDayRuns(day, {groupBy:'job', openGroups:new Set(['["hana"]'])}))""",
            aws_cost_fixture(), walk=True))
        cells = r"((?:<td[^>]*>[^<]*</td>)+)</tr>"
        # The cell before the cost is the Time on AWS cell of the idle row, and the Run time cell of the group row.
        idle = [re.findall(r"<td[^>]*>([^<]*)</td>", match[1])[-2] if (match := re.search(
            "<td>Hana machine with no run</td>" + cells, detail)) else None for detail in details]
        group = [re.findall(r"<td[^>]*>([^<]*)</td>", match[1])[1] if (match := re.search(
            "Hana check and lint</button></td>" + cells, detail)) else None for detail in details]
        self.assertEqual(idle, ["2h 22m", "—", "58m"])
        # A group with no run has no run time, as other groups with no run.
        self.assertEqual(group, ["21s", "—", "—"])

    def test_aws_cost_times_use_the_user_zone(self) -> None:
        for zone, rule, start, header in (
            ("America/Los_Angeles", "In Pacific time, a day starts at <b>4:00 PM on the day before</b> and ends at 4:00 PM.",
             "Sun Nov 22, 4:00 PM PST", "Start (Pacific)"),
            ("America/New_York", "In Eastern time, a day starts at <b>7:00 PM on the day before</b> and ends at 7:00 PM.",
             "Sun Nov 22, 7:00 PM EST", "Start (Eastern)"),
            ("Europe/Berlin", "In Central European time, a day starts at <b>1:00 AM</b> and ends at 1:00 AM on the next day.",
             "Mon Nov 23, 1:00 AM GMT+1", "Start (Central European)"),
        ):
            with self.subTest(zone=zone):
                actual = cast(list[str], self.page_expression(
                    "[awsDayRule('2026-11-23'), awsDateTime(awsDate('2026-11-23')), awsRunHeaders()[0]]",
                    {"zone": zone}))
                self.assertEqual([" ".join(actual[0].split()), *actual[1:]], [rule, start, header])

    def test_aws_cost_tile_names_a_late_read_and_its_recorded_error(self) -> None:
        read_at = int(datetime(2026, 11, 19, 21, 43, tzinfo=UTC).timestamp())
        due_at = read_at + 86400
        cases = (
            (due_at - 60, None, "The next AWS read is due Fri Nov 20, 1:43 PM PST"),
            (due_at + 60, None, "No AWS read since Nov 19"),
            (due_at + 60, "AWS refuses the key", "No AWS read since Nov 19: AWS refuses the key"),
        )
        for now, error, expected in cases:
            with self.subTest(expected=expected):
                actual = self.page_expression(f"(Date.now = () => {now * 1000}, awsNextRead(data))", {
                    "zone": "America/Los_Angeles", "read_at": read_at, "next_read_at": due_at, "read_error": error},
                    walk=True)
                self.assertEqual(actual, expected)

    def test_aws_cost_history_shows_zero_runs_as_a_count(self) -> None:
        days: list[dict[str, object]] = [{"day": "2026-11-21", "state": "estimate", "amount_usd": "1.21", "runs": 0, "runs_list": []},
                {"day": "2026-11-20", "state": "none", "amount_usd": None, "runs": 0, "runs_list": []},
                {"day": "2026-11-19", "state": "none", "amount_usd": None, "runs": 5, "runs_list": []}]
        cells = cast(list[str], self.page_expression(
            "awsPeriods('day', data.days).map(row => awsHistoryRow(row, 0, data, {day:121}, new Map(), new Map())"
            + ".match(/<td class=\"num[^\"]*\">([^<]*)<\\/td>/)[1])",
            {"zone": "America/New_York", "today": "2026-11-21", "records_start": "2026-11-19", "price_day": None,
             "days": days}, history=True))
        self.assertEqual(cells, ["0", "no record", "5"])

    def test_aws_cost_csv_joins_run_parts_across_bill_days(self) -> None:
        fixture = aws_cost_fixture()
        csv_text = cast(str, self.page_expression("awsRunsCsv(data.days)", fixture, walk=True))
        # The run that crosses midnight has one part on Nov 17 and one on Nov 18. Its CSV row costs both parts.
        parts = [run for day in cast(list[dict[str, list[dict[str, object]]]], fixture["days"])
                 for run in day["runs_list"] if run["id"] == "midnight"]
        joined_cents = sum(round(float(str(run["cost_usd"])) * 100) for run in parts)
        self.assertEqual((len(parts), joined_cents), (2, 5))
        lines = csv_text.splitlines()
        self.assertEqual(lines[0], '"UTC day","Start (Eastern)","Job","Unit","Region","Zone","Machine type",'
                                    + '"Time on AWS (seconds)","Cost (USD)","Mode"')
        self.assertEqual(len(lines), 2987)
        self.assertTrue(lines[1].startswith('"2026-11-19","2026-11-19T04:07:00-05:00",'))
        self.assertIn('"integrate","report","us-east-1","us-east-1a","c7i.8xlarge",574,0.02,"Spot"', lines[1])
        self.assertRegex(csv_text, r'"m7a\.8xlarge",574,\d+\.\d{2},"On-Demand"')
        self.assertIn('"2026-11-17","2026-11-17T18:59:00-05:00","","","us-east-1","","c7i.8xlarge",120,0.05,"Spot"',
                      lines)
        self.assertIn('"2026-11-08"', lines[-1])
        self.assertNotIn("Costs with no run", csv_text)
        self.assertNotIn("Hana machine with no run", csv_text)

    def test_aws_cost_period_sums_use_utc_weeks_and_clip_a_week_under_its_month(self) -> None:
        actual = self.page_expression("""(() => {
          const totals = rows => rows.map(row => [awsPeriodName(row), awsAmount(row), row.runs]);
          const months = awsPeriods('month', data.days);
          return {
            weeks: totals(awsPeriods('week', data.days)),
            months: totals(months),
            years: totals(awsPeriods('year', data.days)),
            clipped: months.map(month => totals(awsPeriods('week', month.days, month))),
          };
        })()""", {"days": [
            {"day": "2027-01-02", "amount_usd": "0.30", "runs": 2, "state": "estimate"},
            {"day": "2027-01-01", "amount_usd": "0.00", "runs": 0, "state": "billed"},
            {"day": "2026-12-31", "amount_usd": "0.10", "runs": 3, "state": "final"},
            {"day": "2026-12-30", "amount_usd": None, "runs": 0, "state": "none"},
            {"day": "2026-12-27", "amount_usd": "0.20", "runs": 1, "state": "billed"},
        ]}, walk=True)
        self.assertEqual(actual, {
            "weeks": [["Dec 28 to Jan 3", "~$0.40", 5], ["Dec 21 to Dec 27", "$0.20", 1]],
            "months": [["January 2027", "~$0.30", 2], ["December 2026", "$0.30", 4]],
            "years": [["2027", "~$0.30", 2], ["2026", "$0.30", 4]],
            "clipped": [[["Jan 1 to Jan 3", "~$0.30", 2]],
                        [["Dec 28 to Dec 31", "$0.10", 3], ["Dec 21 to Dec 27", "$0.20", 1]]],
        })

    def test_the_running_kill_cell_has_a_tip_when_no_stop_is_available(self) -> None:
        # List 1076: the Kill cell at the row end holds the PID; the PID has no column of its own.
        data = {"total": 64, "cap": 48, "taken": 4, "read_at": 200, "waiters": [],
                "walk": [{"name": "test affected", "queued": True, "pid": 17}]}
        html = cast(str, self.page_expression("(renderWalk(data), $('walk').innerHTML)", data, walk=True))
        root = ElementTree.fromstring(f"<root>{html}</root>")
        cell = next(cell for cell in root.findall(".//td[@class='kill']") if cell.get("data-pid") == "17")
        self.assertEqual(cell.attrib.get("title"), "Kill is not available for this run yet")
        self.assertIsNone(cell.find("button"))
        self.assertIsNone(cell.text)
        self.assertEqual(root.findall(".//td[@class='pid']"), [])
        self.assertNotIn(">17<", html)

    def test_a_waiting_row_names_its_pid_in_the_tooltip(self) -> None:
        # List 1076: the Waiting table has no Pid column, so the row tooltip names the PID.
        data = {"total": 64, "cap": 48, "taken": 4, "read_at": 200, "walk": [],
                "waiters": [{"name": "report", "since": 100, "need": 1, "pid": 4242},
                            {"name": "cloud", "since": 100, "need": 1, "kind": "cloud"}]}
        tips = cast(list[list[dict[str, object]]], self.page_expression(
            "['wait:fixture-wait-0', 'wait:fixture-wait-1'].map(key => tooltipRows(key, data))", data))
        self.assertEqual([row["value"] for row in tips[0] if row["label"] == "PID"], ["4242"])
        self.assertEqual([row for row in tips[1] if row["label"] == "PID"], [])

    def page_expression(self, expression: str, data: object, *, walk: bool = False, swap: bool = False,
                        queue_move: bool = False, history: bool = False) -> object:
        html = Path(memory_feed.__file__).with_name("memory_live.html").read_text()
        html = html.replace("__RUNNING_TABLE_RULE__", json.dumps(memory_feed.RUNNING_TABLE_RULE))
        functions = html[html.index("function field("):html.index("const tip =")]
        if history:
            functions += html[html.index("function awsCurrentNote("):html.index("function renderAwsCosts(")]
        # The page measures text on a canvas, which node does not have.
        constants = "const programTextWidth = text => 6 * text.length;\n"
        if walk:
            functions += html[html.index("function rowAdd("):html.index("const queueMovePath =")]
            start = html.index("const RUN_COST_FORMAT")
            functions += html[start:html.index("document.addEventListener('click'", start)]
        if walk or history:
            functions += html[html.index("function esc(s)"):html.index("const consoleHidden =")]
            constants += """
const elements = new Map();
const $ = id => {
  if (!elements.has(id)) {
    const classes = new Set();
    elements.set(id, {style: {}, classes, classList: {toggle(name, active) {
      if (active) classes.add(name);
      else classes.delete(name);
    }}, setAttribute(name, value) { this[name] = value; }, removeAttribute(name) { delete this[name]; },
      open: true, querySelector: () => ({})});
  }
  return elements.get(id);
};
function fitLabels() {}
"""
        if queue_move:
            start = html.index("const queueMovePath =")
            functions += html[start:html.index("const mergeGroupDialog =", start)]
            constants += """
const document = {activeElement:null};
function beginCapUpdate() { return null; }
function showKillResults() {}
let painted;
renderWalk = reading => { painted = reading; };
"""
        if swap:
            start = html.index("const swapView =")
            functions += html[start:html.index('document.addEventListener("click", (e) => {', start)]
            constants += "function placeLimitLabels() {}\nconst document = {querySelectorAll: () => []};\n"
        script = "const data = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n" + (
            "if (data.zone) awsZone = data.zone;\n") + (
            "runningRows = runningRowsFor(data, true, 0);\n" if walk else "") + (
            "process.stdout.write(JSON.stringify(" + expression + "));\n")
        payload: dict[str, object] = {"walk": [], "waiters": [], "swap_by": [], "ram": RAM_FIXTURE,
                                      "swap": SWAP_FIXTURE, **cast(dict[str, object], data)}
        for kind, rows in (("run", payload["walk"]), ("wait", payload["waiters"])):
            for index, row in enumerate(cast(list[dict[str, object]], rows)):
                _ = row.setdefault("key", f"fixture-{kind}-{index}")
                _ = row.setdefault("title", {"unit": "", "step": row.get("ci_label") or row["name"]})
                _ = row.setdefault("unit", "")
        reply = evaluate_page_script(functions + constants + "\n", script, json.dumps(payload))
        error = reply.get("error")
        self.assertIsNone(error, error)
        return cast(object, json.loads(reply.get("output", "")))

    def test_each_wait_state_has_a_page_hover_reason(self) -> None:
        for reason, expected in ((admission_records.PressureUnavailable("cannot read PSI"), "memory"),
                                  (admission_records.StartSpacingWait(110), "its turn"),
                                  (admission_records.BehindHead("first", 1, "head-session"), "its turn")):
            with self.subTest(reason=reason):
                hover = self.page_expression("tipText('wait:fixture-wait-0', data)", {"read_at": 200_000, "waiters": [{
                    "name": "fixture", "need": 1, "since": 100, "why": memory_feed.wait_why(reason)}]})
                self.assertIn("Waits for  "+expected, str(hover))

    def test_long_wait_uses_the_full_width_above_the_missing_aws_lane_details(self) -> None:
        wait = admission_records.RunLimitWait(1, 1, "claude_commands", "natedev")
        key = "lanes.claude-aws.claude_commands"
        data = {"read_at": 200, "waiters": [{"name": "fixture", "need": 1, "since": 100,
            "why": memory_feed.wait_why(wait), "runs_on": "natedev",
            "because": f"mac-linux: busy · aws: The lane is missing. Set {key} in build_targets.conf."}]}
        html = str(self.page_expression("tooltipHtml('wait:fixture-wait-0', data)", data, walk=True))
        tooltip = ElementTree.fromstring(html)
        fields = list(tooltip)
        for label, value in (("Waits for", "1 of 1 claude_commands runs on natedev"),
                             ("Details", f"{key} in build_targets.conf")):
            index = next(index for index, field in enumerate(fields) if field.tag == "dt" and field.text == label)
            self.assertIsNone(fields[index + 1].text)
            self.assertEqual((fields[index + 2].get("class"), fields[index + 2].text), ("long", value))
        # nate, 12-16 (L2918): the machines show as icons, not names in words.
        self.assertIn("[mac-linux] busy · [aws] no lane set", test_memory_feed.icons_as_names(html))
        self.assertNotIn("The lane is missing", html)

    def test_build_space_wait_shows_the_reason_in_the_chart_and_tooltip(self) -> None:
        wait = admission_records.BuildSpaceLow(8, 10)
        reason = "8 GiB free, 10 GiB required"
        data = {"read_at": 200, "waiters": [{"name": "fixture", "need": 1, "since": 100,
                "why": memory_feed.wait_why(wait), "reason": reason}]}
        chart, tip = cast(list[str], self.page_expression(
            "(renderWalk(data), [$('walk').innerHTML, tooltipHtml('wait:fixture-wait-0', data)])",
            data, walk=True))
        self.assertIn(reason, chart)
        tooltip = ElementTree.fromstring(tip)
        labels = dict(zip((label.text for label in tooltip.findall("dt")),
                          (value.text for value in tooltip.findall("dd")), strict=True))
        self.assertEqual(labels["Waits for"], "build space")
        self.assertEqual(labels["Reason"], reason)

    def test_a_row_with_only_off_machines_shows_no_reason_line(self) -> None:
        reason = "natedev: the target is off"
        for wait in (admission_records.BuildSpaceLow(8, 10), admission_records.BehindHead("first", 1, "head-session")):
            for off_targets in ([], ["natedev"]):
                with self.subTest(wait=wait, off_targets=off_targets):
                    row = {"name": "fixture", "need": 1, "since": 100, "why": memory_feed.wait_why(wait), "reason": reason,
                           "because": reason, "show_reason": True, "targets": [], "off_targets": off_targets}
                    chart, tip = cast(list[str], self.page_expression(
                        "(renderWalk(data), [$('walk').innerHTML, tipText('wait:fixture-wait-0', data).join(' ')])",
                        {"read_at": 200, "waiters": [row, {**row, "order_note": "Newest eligible copy starts first"}]}, walk=True))
                    self.assertEqual(chart.count("the target is off"), 0 if off_targets else 2)
                    # The order note is not a reason line, so it stays.
                    self.assertIn("Newest eligible copy starts first", chart)
                    self.assertIn("the target is off", tip)

    def test_gpu_floor_wait_shows_its_reason_without_a_place(self) -> None:
        reason = "memory safety floor (3.0 GiB)"
        data = {"read_at": 200, "waiters": [
            {"name": "hana build", "need": 9, "since": 100, "place": 0, "why": reason, "reason": reason,
             "targets": ["natedev"], "machine_waits": [
                 {"machine": "natedev", "place": {"kind": "OutsideMemoryLine"}, "reason": reason}]},
            {"name": "demo nextest", "need": 9, "since": 101, "place": 1, "first_in_line": True}]}
        html, hover, machine_hover = cast(list[str], self.page_expression(
            """(renderWalk(data), [$('walk').innerHTML, tooltipHtml('wait:fixture-wait-0', data),
            waitingMachineTooltip('wait:fixture-wait-0', {...data, machinePlacesPending:true})])""",
            data, walk=True))
        page = ElementTree.fromstring(f"<root>{html}</root>")
        for index, place in enumerate(("—", "1")):
            self.assertEqual(page.findtext(f".//tr[@data-tip='wait:fixture-wait-{index}']/td[@class='place']"), place)
        self.assertEqual(page.findtext(".//div[@data-tip='wait:fixture-wait-0']//span[@class='wait-note']"), reason)
        tooltip = ElementTree.fromstring(hover)
        self.assertNotIn("Place in line", [label.text for label in tooltip.findall("dt")])
        self.assertIn(reason, [value.text for value in tooltip.findall("dd")])
        machine_tip = ElementTree.fromstring(machine_hover)
        self.assertEqual([cell.text for cell in machine_tip.findall(".//tbody/tr/td")[1:]], ["—", reason])

    def test_place_one_shows_its_reason_after_a_gpu_floor_wait(self) -> None:
        floor = "memory safety floor (3.0 GiB)"
        reason = "free memory"
        data = {"read_at": 200, "waiters": [
            {"name": "hana build", "need": 9, "since": 100, "place": 0, "why": floor, "reason": floor},
            {"name": "demo nextest", "need": 9, "since": 101, "place": 1, "why": "memory", "reason": reason}]}
        html = self.page_expression("(renderWalk(data), $('walk').innerHTML)", data, walk=True)
        page = ElementTree.fromstring(f"<root>{html}</root>")
        self.assertEqual(page.findtext(".//div[@data-tip='wait:fixture-wait-1']//span[@class='wait-note']"), reason)

    def test_first_numbered_waiter_shows_its_reason_after_a_kept_place(self) -> None:
        floor = "memory safety floor (3.0 GiB)"
        reason = "free memory"
        data = {"read_at": 200, "held_places": [{**self.kept_place_row(), "position": 1}], "waiters": [
            {"name": "hana build", "need": 9, "since": 100, "place": 0, "why": floor, "reason": floor},
            {"name": "demo nextest", "need": 9, "since": 101, "place": 2, "why": "memory", "reason": reason},
            {"name": "demo build", "need": 9, "since": 102, "place": 3, "why": "memory", "reason": reason}]}
        html = self.page_expression("(renderWalk(data), $('walk').innerHTML)", data, walk=True)
        page = ElementTree.fromstring(f"<root>{html}</root>")
        self.assertEqual(page.findtext(".//tr[@data-tip='held:4242-99']/td[@class='place']"), "1")
        self.assertEqual(page.findtext(".//tr[@data-tip='wait:fixture-wait-1']/td[@class='place']"), "2")
        self.assertEqual(page.findtext(".//div[@data-tip='wait:fixture-wait-1']//span[@class='wait-note']"), reason)
        self.assertIsNone(page.find(".//div[@data-tip='wait:fixture-wait-2']//span[@class='wait-note']"))

    def test_a_mac_only_wait_hover_names_what_holds_the_mac_below_can_run_on(self) -> None:
        reason = "held by research for Mac CI restore"
        for because in ("Mac is held", reason, ""):
            waiter = {"name": "tile nextest", "need": 1, "since": 100, "why": "Mac", "runs_on": "mac only", "because": because}
            with self.subTest(because=because):
                html = str(self.page_expression("tooltipHtml('wait:fixture-wait-0', data)", {"read_at":200_000,"waiters":[waiter]}, walk=True))
                grid = ElementTree.fromstring(html)
                self.assertEqual(html.count("Because"), int(bool(because)))
                self.assertEqual(len(grid.findall("dd[@class='long']")), int(len(because)>30))
                if because:
                    self.assertEqual(html.count(because), 1)

    def test_missing_run_use_shows_the_run_state_and_never_unavailable(self) -> None:
        # bob, 11-30 (List 913): a local row with no sample shows its state, or nothing when no state is known.
        row = {"name":"fixture", "unit":"", "showrunner":"", "used":{
            "kind":"RunUseUnavailable", "reason":"private memory.stat is missing"},
            "reserved":4, "counted":4, "queued":True, "keep_text":"full reservation", "progress":{
                "kind":"NoProgress", "reason":"no counter"}}
        hover = self.page_expression("tipText('row:fixture-run-0', data)", {"read_at":200_000, "walk":[row]})
        self.assertEqual(hover, ["fixture  running", "Tokens  —"])
        self.assertNotIn("NaN", str(hover))
        testing = {**row, "progress": {"kind": "RowProgress", "phase": "testing", "done": 2, "total": 4,
                                       "unit": "tests", "percent": 50}}
        self.assertEqual(self.page_expression("data.walk.map(unsampledState)", {"walk": [row, testing]}), ["", "testing"])
        page = Path(memory_feed.__file__).with_name("memory_live.html").read_text()
        self.assertNotIn("Use unavailable", page)

    def test_missing_pressure_keeps_the_other_limit_readings(self) -> None:
        result = self.page_expression("[level(data), tipText('g-full', data), tipText('cap', data)]", {
            "psi":{"some":{"kind":"PressureNotRecorded", "reason":"private PSI is missing"}, "full":1},
            "limits":{"some":25,"full":5}, "pressure":"none", "cap":20,
            "cap_text":"fixture room", "ram": {**RAM_FIXTURE, "room_bytes": 7 * GIB}})
        self.assertIn("neutral", str(result))
        self.assertIn("1.0", str(result))
        self.assertIn("20.0 GiB", str(result))

    def test_the_bar_and_legend_show_the_blocks_in_their_groups(self) -> None:
        page = Path(memory_feed.__file__).with_name("memory_live.html").read_text()
        builds, free, other = ["tools", "queued"], ["reserved", "room", "safety", "swap"], [
            "desktop", "agents", "programs", "kernel", "cache", "unattributed"]
        bar = page[page.index('<div class="bar-wrap'):page.index('<div class="scale')]
        legend = page[page.index('<div class="legend">'):page.index('</details>', page.index('<div class="legend">'))]
        self.assertEqual([part.split('"')[0] for part in bar.split('id="s-')[1:]], [*builds, *free, *other])
        # The user, 11-15: each legend group sits under its own heading, so the legend ties to the bar.
        self.assertEqual([part.split('"')[0] for part in legend.split('data-tip="')[1:]], [
            "g-builds", *builds, "cap", "g-builds", "reserved", "room", "cap",
            "g-free", "reserved", "room", "system", "safety", "swap", "g-else", *other])
        # The user, 11-15: the waiting and progress key sits under the Running and Queued chart.
        walk_card = page[page.index('<div class="walk" id="walk">'):page.index('</main>')]
        key = walk_card[walk_card.index('<div class="walk-key">'):]
        self.assertEqual([part.split('"')[0] for part in key.split('data-tip="')[1:]], ["waiting", "progress"])
        # The user, 11-16: the legend starts collapsed; a click opens it.
        self.assertIn('<details class="legend-box">', page)
        # The user, 11-16: the free tooltip explains free, so the legend has no "How free is worked out" section.
        self.assertNotIn("How free is worked out", page)
        # The user, 11-15: braces name builds, free RAM and everything else; free RAM has three parts.
        self.assertEqual([part.split('"')[0] for part in bar.split('class="brace ')[1:]],
                         ["l1", "l1 free", "l1", "l2 reserved", "l2 free", "l2", "cap"])
        self.assertEqual([part.split('"')[0] for part in bar.split('id="b-')[1:]],
                         ["builds", "free", "else", "reserved", "room", "system", "cap"])
        # The user, 11-17: a short reserve has a red outline; the over-cap box, brace and Shortfall row are gone.
        for removed in ('data-tip="over"', 'data-tip="shortfall"', 'id="bc-reserved"', "bar-over"):
            self.assertNotIn(removed, page)
        # The user, 11-15: the queue cap starts at 0 and ends at the end of free.
        self.assertIn('<div class="brace cap" id="b-cap" data-tip="cap">', bar)
        for removed in ("updateNativeOwnerTips", "pageOwnerTipFields", "nativeTipText", 'id="mark"', 'id="marklabel"'):
            self.assertNotIn(removed, page)

    def test_each_ram_block_tooltip_uses_the_design_text(self) -> None:
        keys = ["g-builds", "tools", "queued", "g-free", "reserved", "room", "system", "safety", "swap",
                "g-else", "desktop", "agents", "programs", "kernel", "cache", "unattributed", "cap", "budget"]
        tips = cast(list[list[str]], self.page_expression(
            "[" + ", ".join(f"tipText('{key}', data)" for key in keys) + "]", {"cap": 31, "cap_text": "fixture"}))
        self.assertEqual(dict(zip(keys, tips, strict=True)), {'g-builds': ['Builds  7.0 GiB', 'RAM that builds use now\nBuild tools  4.0 GiB\n+ Queued builds  3.0 GiB'], 'tools': ['Build tools  4.0 GiB', 'RAM that build tools use now\nrust-analyzer  1.0 GiB\n+ sccache  0.5 GiB\n+ Other build tools  2.5 GiB'], 'queued': ['Queued builds  3.0 GiB', 'RAM of builds the queue started'], 'g-free': ['Free RAM  30.0 GiB', 'RAM that no program holds\nBuild reserved  6.0 GiB\n+ Free  18.0 GiB\n+ System reserved  6.0 GiB'], 'reserved': ['Build reserved  6.0 GiB', 'Held for running builds to grow into'], 'room': ['Free  18.0 GiB', 'Where the next step can start\nQueue cap  31.0 GiB\n− Builds  7.0 GiB\n− Build reserved  6.0 GiB'], 'system': ['System reserved  6.0 GiB', 'RAM kept outside the queue cap\nSafety net  4.0 GiB\n+ Swap coming back  2.0 GiB'], 'safety': ['Safety net  4.0 GiB', 'RAM the queue always leaves free'], 'swap': ['Swap coming back  2.0 GiB', 'RAM held for swap that comes back\nShare held  50.0%'], 'g-else': ['Everything else  27.0 GiB', 'RAM used outside builds\nDesktop  3.0 GiB\n+ Agents  8.0 GiB\n+ Other programs  4.0 GiB\n+ Kernel  3.0 GiB\n+ File and kernel cache  7.0 GiB\n+ Not attributed  2.0 GiB'], 'desktop': ['Desktop  3.0 GiB', 'RAM of the desktop session\nProtected  2.0 GiB'], 'agents': ['Agents  8.0 GiB', 'RAM of agent sessions and their tools'], 'programs': ['Other programs  4.0 GiB', 'RAM of all other programs\nfirefox  2.0 GiB\nzed  1.0 GiB\n5 smaller programs  1.0 GiB'], 'kernel': ['Kernel  3.0 GiB', 'RAM the kernel uses for itself\nCompressed swap (zram)  1.5 GiB\n+ Slab, stacks, page tables  1.0 GiB\n+ Other kernel counters  0.5 GiB'], 'cache': ['File and kernel cache  7.0 GiB', 'Estimated cache outside free RAM'], 'unattributed': ['Not attributed  2.0 GiB', 'RAM without an attribution\nKernel, no counter  1.5 GiB\n+ No program name  0.5 GiB'], 'cap': ['Queue cap  31.0 GiB', 'What builds may use\nBuilds  7.0 GiB\n+ Build reserved  6.0 GiB\n+ Free  18.0 GiB'], 'budget': ['RAM  64.0 GiB', 'Memory across this machine\nBuilds  7.0 GiB\n+ Free RAM  30.0 GiB\n+ Everything else  27.0 GiB']})
        blocks = cast(int, self.page_expression("RAM_BLOCKS.reduce((sum, [, , amount]) => sum + amount(data.ram), 0)", {}))
        self.assertEqual(blocks, 64 * GIB)
        groups = cast(list[int], self.page_expression("['builds', 'free', 'else'].map(group => groupBytes(data.ram, group))", {}))
        self.assertEqual(groups, [7 * GIB, 30 * GIB, 27 * GIB])

    def test_build_tool_parts_keep_the_displayed_total_and_hide_an_empty_remainder(self) -> None:
        for remainder, python_tests, waiting_runs, expected in (
            (0, 264, 248, ["+ Python tests  0.3 GiB", "+ Waiting runs  0.2 GiB"]),
            (128, 136, 248, ["+ Python tests  0.1 GiB", "+ Waiting runs  0.3 GiB", "+ Other build tools  0.1 GiB"]),
            (192, 256, 64, ["+ Python tests  0.3 GiB", "+ Waiting runs  <0.1 GiB", "+ Other build tools  0.2 GiB"]),
            (492, 20, 0, ["+ Python tests  <0.1 GiB", "+ Waiting runs  0.0 GiB", "+ Other build tools  0.5 GiB"]),
            (163, 155, 194, ["+ Python tests  0.1 GiB", "+ Waiting runs  0.2 GiB", "+ Other build tools  0.2 GiB"]),
            (412, 80, 20, ["+ Python tests  <0.1 GiB", "+ Waiting runs  <0.1 GiB", "+ Other build tools  0.4 GiB"]),
        ):
            ram = {**RAM_FIXTURE, "ci_bytes": 0, "queued_builds_bytes": 5 * GIB, "python_tests_bytes": python_tests * MIB, "waiting_runs_bytes": waiting_runs * MIB,
                   "other_build_tools_bytes": remainder * MIB}
            with self.subTest(remainder=remainder):
                result = self.page_expression("[tipText('tools', data), tipText('cap', data)]", {"ram": ram, "cap": 31})
                self.assertEqual(result, [["Build tools  2.0 GiB", "\n".join([
                    "RAM that build tools use now", "rust-analyzer  1.0 GiB", "+ sccache  0.5 GiB", *expected])],
                    ["Queue cap  31.0 GiB", "What builds may use\nBuilds  7.0 GiB\n+ Build reserved  6.0 GiB\n+ Free  18.0 GiB"]])

    def test_missing_reserves_small_amounts_and_unavailable_readings_have_their_own_text(self) -> None:
        for description, needed, covered, expected in (
                ("Running builds grow into it.", 9, 5,
                 "Running builds grow into it. Needs 9.0 GiB; free RAM covers 5.0 GiB."),
                ("A fixed setting.", 3, 2, "A fixed setting. Needs 3.0 GiB; free RAM covers 2.0 GiB."),
                ("RAM held for swap that comes back.", 6, 1,
                 "RAM held for swap that comes back. Needs 6.0 GiB; free RAM covers 1.0 GiB."),
                ("Running builds grow into it.", 9, 9, "Running builds grow into it.")):
            with self.subTest(description=description, covered=covered):
                ram = {"build_target_bytes": needed * GIB, "build_covered_bytes": covered * GIB,
                       "build_missing_bytes": (needed - covered) * GIB}
                shown = self.page_expression("reserveDescription(data.description, shownReading(data).reserves.build)",
                                             {"description": description, "ram": ram})
                self.assertEqual(shown, expected)
        ram = {**RAM_FIXTURE, "available_bytes": 5 * GIB, "room_bytes": 0, "shortfall_bytes": 7 * GIB,
               "swap_covered_bytes": GIB, "build_covered_bytes": 0, "swap_missing_bytes": GIB,
               "build_missing_bytes": 6 * GIB, "rust_analyzer_bytes": 0, "sccache_bytes": 20 * MIB,
               "build_tools_bytes": 532 * MIB, "ci_bytes": 0,
               "kernel_bytes": {"kind": "ReadingUnavailable", "reason": "meminfo is missing"},
               "kernel_no_counter_bytes": 0}
        tips = cast(list[list[str]], self.page_expression(
            "[reserveAlert(shownReading(data)), tipText('reserved', data), tipText('kernel', data), tipText('tools', data)," +
            " shownReading(data).memory.room.text, tipText('unattributed', data), tipText('system', data)]", {"ram": ram}))
        # The user, 11-17: one line names each reserve that free RAM does not fill.
        self.assertEqual(tips[0], "Free RAM is short by 7.0 GiB. Swap coming back holds 1.0 of 2.0 GiB; Build reserved holds 0.0 of 6.0 GiB.")
        self.assertEqual(tips[1], ["Build reserved  0.0 GiB", "Held for running builds to grow into\nTarget  6.0 GiB\nNot covered  6.0 GiB"])
        self.assertEqual(tips[2], ["Kernel  unavailable", ""])
        self.assertEqual(tips[3], ["Build tools  0.5 GiB", "RAM that build tools use now\nrust-analyzer  0.0 GiB\n+ sccache  <0.1 GiB\n+ Other build tools  0.5 GiB"])
        self.assertEqual(tips[5], ["Not attributed  2.0 GiB", "RAM without an attribution\nKernel, no counter  0.0 GiB\n+ No program name  2.0 GiB"])
        self.assertEqual(tips[4], "0.0 GiB")
        self.assertEqual(tips[6], ["System reserved  5.0 GiB", "RAM kept outside the queue cap\nSafety net  4.0 GiB\n+ Swap coming back  1.0 GiB"])
        small_bytes = round(0.01 * GIB)
        small = {**RAM_FIXTURE, "queued_builds_bytes": small_bytes, "room_bytes": small_bytes}
        self.assertEqual(self.page_expression(
            "[tipText('queued', data)[0], tipText('wait:fixture-wait-0', data)[1]]",
            {"ram": small, "waiters": [{"name": "fixture", "need": 0.03,
                                        "free": small_bytes / GIB, "first_in_line": True}]}),
            ["Queued builds  <0.1 GiB", "Waits for  its turn\nNeeds  <0.1 GiB"])
        empty = {**RAM_FIXTURE, "build_tools_bytes": 0, "queued_builds_bytes": 0, "rust_analyzer_bytes": 0,
                 "sccache_bytes": 0, "other_build_tools_bytes": 0}
        self.assertEqual(self.page_expression("[tipText('tools', data), tipText('g-builds', data)]", {"ram": empty}),
                         [["Build tools  2.0 GiB", "RAM that build tools use now\nrust-analyzer  0.0 GiB\n+ sccache  0.0 GiB\n+ Other build tools  2.0 GiB"],
                          ["Builds  2.0 GiB", "RAM that builds use now\nBuild tools  2.0 GiB\n+ Queued builds  0.0 GiB"]])

    def test_the_status_line_names_the_one_reason_a_start_waits(self) -> None:
        for code, ram, expected in (
            ("unavailable", RAM_FIXTURE, "Memory reading unavailable; build capacity is unknown."),
            # Builds 11-15: a GPU wait also names a memory need that free does not cover.
            ("gpu_slot", RAM_FIXTURE,
             "A GPU test waits: another GPU test holds the GPU test slot. It also needs 3.0 GiB more memory."),
            ("pressure", RAM_FIXTURE, "Memory pressure prevents a new start; free is 18.0 GiB."),
            ("shortfall", {**RAM_FIXTURE, "room_bytes": 0, "shortfall_bytes": 3 * GIB},
             "Nothing is free: the reserves need more than free RAM."),
            ("shortfall", {**RAM_FIXTURE, "room_bytes": 0, "shortfall_bytes": 3 * GIB,
                           "build_missing_bytes": 2 * GIB, "swap_missing_bytes": GIB},
             "Nothing is free: the reserves need more than free RAM."),
            # The user, 11-16: a build reserve over the cap is a promise, not RAM in use.
            ("shortfall", {**RAM_FIXTURE, "room_bytes": 0, "shortfall_bytes": 3 * GIB, "build_missing_bytes": 3 * GIB,
                           "safety_missing_bytes": 0, "swap_missing_bytes": 0},
             "Nothing is free: build reserved needs more than free RAM. A reserve is room a step may still grow into, not RAM in use."),
            ("no_room", {**RAM_FIXTURE, "room_bytes": 0},
             "Nothing is free: the safety net, swap coming back and build reserved use all free RAM."),
            ("one_running_memory_wait", RAM_FIXTURE, "One build runs; another needs 12.0 GiB, but free is 9.0 GiB."),
            ("none", RAM_FIXTURE, ""),
        ):
            with self.subTest(code=code):
                status = {"code": code, "active_local_build_count": 1, "next_need_bytes": 12 * GIB,
                          "check_room_bytes": 9 * GIB}
                self.assertEqual(self.page_expression("statusLine(shownReading(data))", {"ram": ram, "memory_status": status}),
                                 expected)
        fits = {"code": "gpu_slot", "active_local_build_count": 1, "next_need_bytes": 2 * GIB, "check_room_bytes": 9 * GIB}
        self.assertEqual(self.page_expression("statusLine(shownReading(data))", {"ram": RAM_FIXTURE, "memory_status": fits}),
                         "A GPU test waits: another GPU test holds the GPU test slot.")

    def test_swap_titles_color_marked_staff_and_keep_program_titles_plain(self) -> None:
        for title_kind, name, expected in (("staff", "builder", ["builder"]),
                ("program", "builder", []), ("staff", "<unknown>", [])):
            with self.subTest(title_kind=title_kind, name=name):
                data = {"swap_by": [{"name": name, "title_kind": title_kind, "kind": "owner",
                                     "bytes": GIB, "owner_count": 0}]}
                body = str(self.page_expression("(()=>{" + self.role_setup()
                    + "return tooltipHtml('swap:0',data);})()", data, walk=True))
                grid = ElementTree.fromstring(body)
                self.assertEqual(''.join(grid[0].itertext()), name)
                self.assertEqual(grid[1].text, "1.0 GiB")
                self.assertEqual([span.text for span in grid[0].findall('span')], expected)

    def test_swap_chart_colors_only_marked_staff_titles_and_members(self) -> None:
        for title_kind, name, expected in (("staff", "builder", ["builder"]),
                ("program", "builder", []), ("staff", "<unknown>", []), ("", "builder", [])):
            for grouped in (False, True):
                with self.subTest(title_kind=title_kind, name=name, grouped=grouped):
                    owner = {"name": name, "title_kind": title_kind, "kind": "owner", "pool": "outside",
                             "bytes": GIB, "detail": "helper", "owner_count": 0}
                    row = {"name": "1 smaller groups", "kind": "smaller", "pool": "outside", "bytes": GIB,
                           "members": [owner]} if grouped else owner
                    data = {"swap_by": [row], "psi": {"some": 0, "full": 0},
                            "limits": {"some": 10, "full": 10}, "pressure": "none"}
                    body = str(self.page_expression("(()=>{" + self.role_setup()
                        + "renderSwap(data);return $('swaprows').innerHTML;})()", data, walk=True, swap=True))
                    root = ElementTree.fromstring("<root>" + body + "</root>")
                    chart_row = root.find(".//div[@data-tip='swap:0']")
                    assert chart_row is not None
                    self.assertEqual([span.text for span in chart_row.findall(".//span[@class='staff-name']")], expected)
                    if grouped:
                        member = chart_row.find(".//div[@class='swap-members']/div")
                        assert member is not None
                        self.assertEqual("".join(member.itertext()), name + ": 1.0 GiB")
                    else:
                        title = chart_row.find("span[@class='name']")
                        assert title is not None
                        self.assertEqual("".join(title.itertext()), name)
                        self.assertEqual(chart_row.findtext("small"), "helper")

    def test_swap_detail_staff_parts_keep_paths_and_matching_free_text_plain(self) -> None:
        for owner, expected in (("builder", ["builder"]), ("<unknown>", [])):
            with self.subTest(owner=owner):
                data = {"swap_by": [{"name": "Compile", "kind": "owner", "pool": "outside", "bytes": GIB,
                    "detail": owner + " · /fixture/path · helper", "detail_parts": [
                        {"kind": "staff", "text": owner}, {"kind": "text", "text": " · /fixture/path · helper"}]}],
                    "psi": {"some": 0, "full": 0}, "limits": {"some": 10, "full": 10}, "pressure": "none"}
                body = str(self.page_expression("(()=>{" + self.role_setup()
                    + "renderSwap(data);return $('swaprows').innerHTML;})()", data, walk=True, swap=True))
                detail = ElementTree.fromstring("<root>" + body + "</root>").find(".//div[@data-tip='swap:0']/small")
                assert detail is not None
                self.assertEqual("".join(detail.itertext()), owner + " · /fixture/path · helper")
                self.assertEqual([span.text for span in detail.findall("span")], expected)

    def test_swap_detail_parts_keep_the_existing_public_text_filter(self) -> None:
        for path in ("builds.slice/fixture.scope", "user.slice/fixture.service", "—", "/fixture/path"):
            with self.subTest(path=path):
                row: dict[str, object] = {"name": "Compile", "kind": "owner", "pool": "outside", "bytes": GIB,
                    "detail": "builder · " + path + " · helper · 512 MiB"}
                data = {"swap_by": [row], "psi": {"some": 0, "full": 0},
                        "limits": {"some": 10, "full": 10}, "pressure": "none"}
                expression = "(()=>{" + self.role_setup() + "renderSwap(data);return $('swaprows').innerHTML;})()"
                old = str(self.page_expression(expression, data, walk=True, swap=True))
                row["detail_parts"] = [{"kind": "staff", "text": "builder"},
                    {"kind": "text", "text": " · " + path + " · helper · 512 MiB"}]
                new = str(self.page_expression(expression, data, walk=True, swap=True))
                old_detail = ElementTree.fromstring("<root>" + old + "</root>").find(".//div[@data-tip='swap:0']/small")
                new_detail = ElementTree.fromstring("<root>" + new + "</root>").find(".//div[@data-tip='swap:0']/small")
                assert old_detail is not None and new_detail is not None
                self.assertEqual("".join(new_detail.itertext()), "".join(old_detail.itertext()))
                self.assertEqual([span.text for span in new_detail.findall("span")], ["builder"])

    def test_grouped_process_tooltips_color_staff_parts_and_keep_programs_plain(self) -> None:
        data = {"walk": [{"name": "unowned processes (1)", "group": "unowned processes", "used": 0.2,
            "parts": [{"who": "builder · helper", "who_parts": [{"kind": "staff", "text": "builder"},
                {"kind": "text", "text": " · helper"}], "pid": 123, "started_at": 0, "gib": 0.2}]}]}
        body = str(self.page_expression("(()=>{" + self.role_setup()
            + "return tooltipHtml('row:fixture-run-0',data);})()", data, walk=True))
        grid = ElementTree.fromstring(body)
        label = next(cell for cell in grid if "builder" in "".join(cell.itertext()))
        self.assertEqual("".join(label.itertext()), "builder · helper · 123")
        self.assertEqual([span.text for span in label.findall("span")], ["builder"])
        walk = cast(list[dict[str, object]], data["walk"])
        parts = cast(list[dict[str, object]], walk[0]["parts"])
        del parts[0]["who_parts"]
        plain = str(self.page_expression("tooltipHtml('row:fixture-run-0',data)", data, walk=True))
        self.assertEqual("".join(grid.itertext()), "".join(ElementTree.fromstring(plain).itertext()))

    def test_captions_stay_plain_and_route_text_colors_marked_staff_parts(self) -> None:
        about = "Runs every test module"
        because = "Held by builder"
        data = {"waiters": [{"name": "Compile", "unit": "", "about": about, "runs_on": "mac",
            "kind": "build-step", "because": because, "because_parts": [
                {"kind": "text", "text": "Held by "}, {"kind": "staff", "text": "builder"}]}]}
        body = str(self.page_expression("(()=>{" + self.role_setup()
            + "return tooltipHtml('wait:fixture-wait-0',data);})()", data, walk=True))
        grid = ElementTree.fromstring(body)
        caption = grid.find("dd[@class='caption']")
        assert caption is not None
        self.assertEqual(caption.text, about)
        self.assertEqual(list(caption), [])
        reason = next(cell for cell in grid if cell.tag == "dd" and "".join(cell.itertext()) == because)
        self.assertEqual([span.text for span in reason.findall("span")], ["builder"])

    def test_worker_only_swap_tooltip_keeps_the_base_fields(self) -> None:
        fixture = test_memory_feed.MemoryFeedTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        owner = unit_labels.make_labels("impl2", unit_labels.NoShowrunner(), unit_labels.UnitWithoutRunningDirector("research"))
        row, = (row for row in fixture.owner_swap_reading(owner, step_name="between steps").rows
                if row.get("kind") == "owner")
        self.assertEqual((row["name"], row.get("unit"), row.get("showrunner")), ("impl2", "research", "—"))
        self.assertEqual(self.page_expression("tipText('swap:0', data)", {"swap_by": [row]}),
                         ["impl2  1.0 GiB", "Swap charged to this program"])

    def test_swap_rows_use_their_own_text_and_show_one_owner_only(self) -> None:
        def row(name: str, kind: str, amount: int, **extra: object) -> dict[str, object]:
            return {"name": name, "detail": "fixture", "swap": amount / GIB, "bytes": amount, "kind": kind,
                    "pool": "outside", "category": "", "members": [], "owner_count": 0, **extra}
        rows = [
            row("Agents (3)", "owner", GIB, category="agents", owner_count=3, showrunner="builds", unit="report"),
            row("hana nextest", "owner", 3 * MIB, owner_count=1, showrunner="builds", unit="report"),
            row("2 smaller groups", "smaller", 2048, owner_count=2,
                members=[{"name": "a", "bytes": 1024}, {"name": "b", "bytes": 1024}]),
            row("Unclassified groups", "ungrouped", 512),
            row("Not attributed", "unattributed", 4 * MIB),
            row("Reading difference", "difference", -2 * MIB),
            row("All swap used", "total", 3 * GIB, pool="all"),
        ]
        tips = cast(list[list[str]], self.page_expression(
            "[...data.swap_by.map((row, index) => tipText(`swap:${index}`, data)), tipText('swap-pool:outside', data)," +
            " tipText('swap-pool:builds_ci', data)]", {"swap_by": rows}))
        self.assertEqual(tips, [
            ["Agents (3)  1.0 GiB", "Swap charged to this program"],
            ["hana nextest  3.0 MiB", "Swap charged to this program\nShowrunner  builds"],
            ["2 smaller groups  2.0 KiB", "Swap of the smaller named groups"],
            ["Unclassified groups  512.0 B", "Swap without a program name"],
            ["Not attributed  4.0 MiB", "Swap without a matching group"],
            ["Reading difference  −2.0 MiB", "Group readings above the host total"],
            ["All swap used  3.0 GiB", "Swap across this machine"],
            ["Outside builds and CI  2.0 GiB", "Reserve share  50.0%\nSwap coming back  2.0 GiB"],
            ["Builds and CI  1.0 GiB", "Swap outside the reserve target"]])
