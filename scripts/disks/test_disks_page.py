from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from xml.etree import ElementTree
from typing import cast, override
from unittest import mock

from scripts.build_queue import memory_files
from scripts.review_links.browser_test_support import firefox_probe_results
from scripts.disks import disks_page
from scripts.disks.test_measure import FIXTURES, successive_reports
from scripts.production import staff
from scripts.lib import session_folder, test_hang_guard
from scripts.lib.process_group import run_process_group
from scripts.lint.memory_test_support import write_config_fixture
from scripts.review_links import page_frame, record_table, test_page_frame

GIB = 1 << 30
SETTINGS: disks_page.PageSettings = {"slider_min_gib": 1, "slider_default_gib": 10, "cache_seconds": 600, "poll_seconds": 5,
                                     "wait_seconds": 3600,
                                     "names": {"/build": "Build </script> drive"}}


def folder(name: str, size: int, children: list[dict[str, object]] | None = None) -> dict[str, object]:
    listed = children or []
    return {"name": name, "size": size, "children": listed}


TREE = folder("/build", 100 * GIB, [
    folder("cargo", 60 * GIB, [folder("1", 30 * GIB, [folder("debug", 20 * GIB)]), folder("2", 20 * GIB),
                               folder("3", 5 * GIB), folder("4", 4 * GIB)]),
    folder("paths", 30 * GIB, [folder("home", 2 * GIB)]),
    folder("small", 3 * GIB),
])


NOW = 1000 * 86400
def session(name: str, size: int | None, state: str, held: list[dict[str, object]] | None = None) -> dict[str, object]:
    return {"name": name, "size": size, "state": state, "held": held or [], "measured_at": NOW if size is not None else None}


SESSIONS: dict[str, object] = {"root": "/session", "sessions": [
    session("fps", 28 * GIB, "running", [{"name": "run", "task": "phase:fps/3", "ended": False},
                                         {"name": "center-shot", "task": "phase:fps/3", "ended": True}]),
    session("lfo", 7 * GIB, "ended"),
    session("demo", GIB, "running", [{"name": "<scratch>", "task": "phase:demo/1", "ended": False}]),
    session("<b>", 0, "unknown"), session("sdlc", None, "running")]}


class DisksPageTests(unittest.TestCase):
    @override
    def setUp(self) -> None:
        configuration = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(configuration / "disks.conf", "cache_seconds=600\n")
        _ = write_config_fixture(configuration / "statusline.conf",
            "role.unit-director=#ffaf02\nrole.showrunner=#a379fd\nrole.producer=#90fe42\nrole.worker=#ff9898\n")
        staff_file = configuration / "staff.json"
        _ = staff_file.write_text('{"schema": 1, "rows": []}')
        session_root = configuration / "sessions"
        session_root.mkdir()
        # Staff reads the machine list.
        _ = shutil.copy(Path(__file__).parents[2] / "config" / "machines.conf", configuration)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "CONF_DIR": str(configuration), "STAFF_FILE": str(staff_file), session_folder.ROOT_ENV: str(session_root),
            "USER_ZONE": "America/New_York",
        })))

    def test_session_names_use_owner_roles_and_held_folder_names_stay_plain(self) -> None:
        members = staff.StaffSnapshot((
            staff.StaffRow(staff.StaffId("runner-id"), "showrunner", "builds", staff.StaffRoot(),
                           current_session=staff.StaffId("runner-session")),
            staff.StaffRow(staff.StaffId("report-id"), "unit", "report", staff.StaffRoot(),
                           current_session=staff.StaffId("report-session")),
            staff.StaffRow(staff.StaffId("tracker-id"), "producer", "tracker", staff.StaffRoot(),
                           current_session=staff.StaffId("tracker-session")),
            staff.StaffRow(staff.StaffId("worker-id"), "worker", "impl", staff.StaffRoot(),
                           current_session=staff.StaffId("worker-session")),
        ))
        session_root = Path(os.environ[session_folder.ROOT_ENV])
        for folder, owner in (("report-impl-2", "worker-id"), ("impl", "unknown")):
            path = session_root / folder
            path.mkdir()
            session_folder.write_record(path, {"owner": owner, "session_id": "test-session"})
        cases = (("builds", "role.showrunner", "#a379fd"), ("report", "role.unit-director", "#ffaf02"),
                 ("tracker", "role.producer", "#90fe42"), ("report-impl-2", "role.worker", "#ff9898"),
                 ("impl", "", ""), ("<b>", "", ""))
        report = {"sessions": [session(name, GIB, "running", [{"name": "builds", "task": "builds", "ended": False}])
                               for name, _, _ in cases]}
        with mock.patch.object(staff, "snapshot", return_value=members):
            registry = re.search(r"<script>(window\.staffNames=.*?)</script>", self.page_html(), re.DOTALL)
            assert registry is not None
            rendered = cast(list[str], self.run_drive("globalThis.window = globalThis;" + registry[1] + """
                sessionReport = input.report;
                result = [sessionRows(sessionReport, sessionsAtLeast(sessionReport, 0)),
                    ...sessionReport.sessions.map(row => tipFor("session:" + row.name))];
            """, extra={"report": report}))
        rows = ElementTree.fromstring(f"<tbody>{rendered[0]}</tbody>")
        for row, tip, (name, role, color) in zip(rows, rendered[1:], cases, strict=True):
            with self.subTest(name=name):
                grid = ElementTree.fromstring(tip)
                for label in (row[0], grid[0]):
                    self.assertEqual("".join(label.itertext()), name)
                    if role:
                        span = label.find("span")
                        assert span is not None
                        self.assertEqual((span.get("data-color-text"), span.get("style")), (role, f"color:{color}"))
                    else:
                        self.assertEqual(list(label), [])
                self.assertEqual(grid[4].text, "builds")
                self.assertEqual(grid[5].text, "held · Task builds")
                self.assertEqual((list(grid[4]), list(grid[5])), ([], []))

    def test_a_refresh_colors_a_new_session_folder(self) -> None:
        page = self.page_html()
        registry = re.search(r"<script>(window\.staffNames=.*?)</script>", page, re.DOTALL)
        assert registry is not None
        name = "report-impl-2"
        root = Path(os.environ[session_folder.ROOT_ENV])
        path = root / name
        path.mkdir()
        session_folder.write_record(path, {"owner": "worker-id", "session_id": "worker-session"})
        member = staff.StaffRow(staff.StaffId("worker-id"), "worker", "impl", staff.StaffRoot(),
                                current_session=staff.StaffId("worker-session"))
        with mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((member,))):
            answer: dict[str, object] = {"roots": [], "sessions": {"root": str(root), "sessions": [session(name, GIB, "running")]},
                      "staff_names": disks_page.session_name_registry(disks_page.current_session_folders())}
        rendered = cast(list[str], self.run_drive(page_frame.ACTION_STATUS_SCRIPT
            + "globalThis.window = globalThis;" + registry[1] + """
            const card = new Element();
            document.getElementById = () => card;
            const updateSessions = sessionsView(card);
            function render() { renderCards(); }
            const before = window.staffNames.html(input.name);
            show(input.answer);
            result = [before, card.querySelector("tbody").innerHTML, tipFor("session:" + input.name)];
        """, extra={"answer": answer, "name": name}, page=page))
        self.assertEqual(rendered[0], name)
        row = ElementTree.fromstring(f"<tbody>{rendered[1]}</tbody>")[0]
        tip = ElementTree.fromstring(rendered[2])
        for label in (row[0], tip[0]):
            span = label.find("span")
            assert span is not None
            self.assertEqual((span.text, span.get("data-color-text"), span.get("style")),
                             (name, "role.worker", "color:#ff9898"))

    def test_session_tooltip_keeps_held_folder_names_plain(self) -> None:
        runner = staff.StaffRow(staff.StaffId("runner-id"), "showrunner", "builds", staff.StaffRoot(),
                                current_session=staff.StaffId("runner-session"))
        with mock.patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((runner,))):
            page = self.page_html()
        self.assertIn('"roleLabels": {}', page)
        registry = re.search(r"<script>(window\.staffNames=.*?)</script>", page, re.DOTALL)
        assert registry is not None
        row = session("builds", 0, "running", [{"name": "builds", "task": "builds", "ended": False}])
        session_body = cast(str, self.run_drive("globalThis.window = globalThis;" + registry[1] + """
            result = stepTip.tipRowsHtml(sessionTip(input.row));
        """, extra={"row": row}, page=page))
        session_grid = ElementTree.fromstring(session_body)
        name = session_grid[0].find("span")
        assert name is not None
        self.assertEqual(name.text, "builds")
        self.assertEqual(name.get("data-color-text"), "role.showrunner")
        self.assertEqual(name.get("style"), "color:#a379fd")
        folder = next(cell for cell in session_grid if cell.tag == "dt" and cell.text == "builds")
        self.assertEqual(list(folder), [])

    def test_publish_writes_the_frame_style_and_settings_into_the_page(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            page = disks_page.publish(Path(directory) / "page", SETTINGS).read_text()
        self.assertIn(page_frame.STYLE, page)
        self.assertIn(page_frame.action_failure("measure-failure"), page)
        self.assertIn(page_frame.ACTION_STATUS_SCRIPT, page)
        button = re.search(r'<button type="button" id="measure-now"[^>]*>.*?</button>', page, re.DOTALL)
        assert button is not None
        self.assertIn('aria-label="Measure now" title="Measure now"', button[0])
        self.assertIn(page_frame.icon_svg("refresh-cw"), button[0])
        self.assertIn('<span class="page-status-state">' + button[0], page)
        self.assertIn('</h1><p class="page-status"', page)
        self.assertIn('data-status-age hidden></span><span data-status-trip hidden></span>', page)
        self.assertIn('data-status-render hidden></span><span data-status-reason hidden></span>', page)
        body = re.sub(r'<script\b[^>]*>.*?</script>', '', page.split('<body>', 1)[1], flags=re.DOTALL)
        self.assertNotIn("__", body)
        settings_text = page.split('type="application/json">', 1)[1].split("</script>", 1)[0]
        self.assertEqual(json.loads(settings_text.replace("<\\/", "</")), SETTINGS)
        # The step tooltip rules and code come from the Builds page as they are, so the two pages share them.
        tip = disks_page.shared_step_tip(memory_files.PAGE_SOURCE.read_text())
        self.assertIn("#tip {", tip.style)
        self.assertIn("function tooltipRows(", tip.script)
        self.assertIn(tip.style, page)
        self.assertIn(tip.script, page)
        self.assertNotIn("__STEP_TIP_", page)
        scripts = re.findall(r'<script\b[^>]*>(.*?)</script>', page, flags=re.DOTALL)
        self.assertEqual(re.findall(r'\b__[A-Z][A-Z0-9_]*__\b', "\n".join(scripts)), [])
        session_tip = cast(str, self.run_drive("""
            sessionReport = input.sessions;
            result = tipFor("session:fps");
        """, extra={"sessions": SESSIONS}, page=page))
        self.assertIn("28 GiB", [cell.text for cell in ElementTree.fromstring(session_tip).findall("dd")])
        with self.assertRaises(ValueError):
            _ = disks_page.shared_step_tip("no marked parts")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_the_real_loader_shows_successive_version_two_reports(self) -> None:
        names = ("first-walk", "ready", "rewalk", "completed", "additive-fields")
        with tempfile.TemporaryDirectory() as directory:
            reports = dict(zip(names, successive_reports(Path(directory), names), strict=True))
        setup = r"""<script>
const reports = REPORTS, nativeFetch = fetch;
let reportName = "first-walk", capacityReads = 0, postCount = 0;
Date.now = () => (reports.completed.updated_at + 100) * 1000;
window.fetch = async (url, options) => {
  if (url === "sizes.json" && reportName === "heartbeat") return new Response(JSON.stringify(
    {...reports.ready, updated_at: reports.rewalk.updated_at}));
  if (url === "sizes.json") return new Response(JSON.stringify(reports[reportName]));
  if (url === "disks.json") {
    capacityReads++;
    return {ok: true, json: async () => ({generation: capacityReads, drives: [
      {mount: "/build", total: 1000 * 1024**3, free: 390 * 1024**3, used: 610 * 1024**3, floor: 80 * 1024**3}
    ]})};
  }
  if (url === "measure") {
    postCount++;
    const roots = reports.ready.roots.filter(root => root.path !== "/session").map(({folders, ...root}) => root);
    return new Response(JSON.stringify({updated_at: reports.ready.updated_at, roots, failures: []}));
  }
  return nativeFetch(url, options);
};
</script>""".replace("REPORTS", json.dumps(reports))
        probe = r"""<script>
(async () => {
  const failures = [], check = (passed, label) => { if (!passed) failures.push(label); };
  const showReport = async name => { reportName = name; await pageRefresh.refresh(true); };
  const state = () => document.querySelector("#drives > .card:first-child .root-state")?.textContent;
  const cells = path => [...document.querySelector(`td[title="${path}"]`).parentElement.cells]
    .map(cell => (cell.querySelector(".mobile-age") ? cell.firstChild : cell).textContent.trim());
  try {
    await showReport("first-walk");
    check(state() === "Folder sizes are being measured now." && cells("/build").slice(1, 3).join("|") === "not measured yet|",
          "The first walk shows an unread root.");
    check(document.querySelector(".free").textContent.includes("390 GiB free"), "Capacity comes from disks.json.");
    await showReport("ready");
    const button = document.getElementById("measure-now");
    const measureStarted = new Promise(resolve => button.addEventListener("click", () => requestAnimationFrame(resolve), {once: true}));
    button.click();
    await measureStarted;
    check(button.disabled && postCount === 1, "Measure now makes one request.");
    check(button.textContent.trim() === "Measuring", "The button shows the measure state.");
    const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
    check(getComputedStyle(button.querySelector("svg")).animationName === (reduced ? "none" : "measure-spin"),
          "The button icon respects reduced motion.");
    check(!document.querySelector("[data-page-status] [data-status-reason]").textContent.includes("Measuring"),
          "The status line has no measure text.");
    const original = cells("/build/cargo");
    const slider = document.querySelector("#drives input");
    slider.value = "0";
    slider.dispatchEvent(new Event("input"));
    check(cells("/build/awaiting").slice(1, 3).join("|") === "not measured yet|", "An unread folder has no age.");
    check(cells("/build/empty").slice(1, 3).join("|") === "0 MiB|2 minutes ago", "A measured zero has an age.");
    // A narrow card hides the entire column. Measure both fills in a wide card.
    const card = slider.closest(".card");
    card.style.width = "60rem";
    const shareWidth = path => document.querySelector(`td[title="${path}"]`).parentElement
      .querySelector(".seg")?.getBoundingClientRect().width ?? 0;
    check(shareWidth("/build/empty") === 0 && shareWidth("/build/cargo") > 0,
          "Only a folder with a positive size has a fill.");
    const small = document.createElement("div");
    small.style.width = "40px";
    small.innerHTML = walk({depth: 1, parentStart: 195, parentSize: 5, start: 195, size: 5}, 200);
    card.append(small);
    const [outline, fill] = [".span", ".seg"].map(part => small.querySelector(part).getBoundingClientRect());
    check(Math.min(fill.right, outline.right - 1) - Math.max(fill.left, outline.left + 1) >= 1
          && outline.right <= small.getBoundingClientRect().right, "A small folder at the end of the bar keeps a visible fill.");
    small.remove();
    card.style.removeProperty("width");
    check(cells("/build/removed")[1] === "1.0 GiB", "The old folder is present.");
    await showReport("heartbeat");
    check(button.disabled && measuring.request.pending.size === 2, "A new report time does not complete either walk.");
    await showReport("rewalk");
    check(state() === "Folder sizes are being measured now." && button.disabled && cells("/build/cargo").join("|") === original.join("|"),
          "Walking keeps the last size and age.");
    check(!document.querySelector('td[title="/build/new"]'), "A new partial sample does not add a row.");
    check(!measuring.request.pending.has("/archive") && measuring.request.pending.has("/build"),
          "A new attempt ID completes the failed root while the other root walks.");
    await showReport("completed");
    check(state() === undefined && !button.disabled && cells("/build/cargo")[1] === "265 GiB", "A later walk finishes the request.");
    check(button.textContent.trim() === "Measure now" && getComputedStyle(button.querySelector("svg")).animationName === "none",
          "The button stops when the walk ends.");
    check(!document.querySelector('td[title="/build/removed"]'), "A folder absent from the report loses its row.");
    check([...document.querySelectorAll(".root-state")].some(node =>
          node.textContent === "Folder sizes are not available on this drive. Cause: The filesystem does not support file handles."), "The bad root shows its cause.");
    check(cells("/session/report")[1] === "25 GiB", "An independent session root shows its size.");
    document.querySelector('tr[data-path="/build/cargo"]').click();
    check(cells("/build/cargo/target")[0] === "target", "A tracked child remains under its tracked parent.");
    await showReport("additive-fields");
    check(state() === undefined && cells("/build")[1] === "600 GiB", "Additive fields leave the reported root size intact.");
    const long = "/build/cargo-liner/tonnage/berth-answer";
    const sample = {bytes: 28 * GIB, measured_at: reports.completed.updated_at};
    const children = ["nested-folder-with-a-long-name", "leaf", "three", "four", "five", "six", "seven", "eight  spaces"];
    const folders = {
      "/build": {...sample, bytes: 60 * GIB}, "/build/a": sample, "/build/a/sub": sample,
      [long]: sample,
    };
    const parents = [];
    let path = long;
    for (const child of children) {
      parents.push(path);
      path += "/" + child;
      folders[path] = sample;
    }
    const tree = sampleTree({path: "/build", folders});
    driveViews.get("/build")({...data.drives.find(drive => drive.mount === "/build"), tree});
    for (const path of parents) document.querySelector(`tr[data-path="${path}"]`).click();
    document.getElementById("sessions").hidden = false;
    updateSessions({root: "/session", sessions: [
      {name: "cargo-liner-tonnage-berth-answer", state: "running", size: sample.bytes,
       measured_at: sample.measured_at, held: [{name: "scratch/phase-review/long-folder-name"}, {name: "run"}]},
      {name: "active", state: "running", size: sample.bytes, measured_at: Date.now() / 1000, held: []},
    ]});
    for (const [width, font] of [[390, 16], [390, 32], [500, 16], [700, 16], [1400, 16]]) {
      document.documentElement.style.fontSize = font + "px";
      frameElement.style.width = width + "px";
      const page = document.documentElement;
      const table = document.querySelector("#drives .tree");
      const names = [...table.querySelectorAll(".folder-name")];
      const expected = ["/build", "/build/a", long, ...children];
      const sessionRow = document.querySelector(".sessions tbody tr");
      const sessionBlock = width <= 700;
      if (sessionBlock) {
        names.push(...sessionRow.querySelectorAll("td.path, .names"));
        expected.push("cargo-liner-tonnage-berth-answer", "scratch/phase-review/long-folder-name, run");
      }
      if (width <= 560) {
        check(table.rows[1].cells[0].clientWidth > table.rows[1].cells[1].clientWidth,
              "The name has more room than the size and age.");
        const deep = table.querySelector(`td[title="${path}"] .folder-name`);
        check(getComputedStyle(deep).whiteSpace === "pre-wrap", "The deep name keeps both spaces.");
      }
      for (const value of expected) {
        check(names.some(name => name.textContent === value && name.clientWidth > 0 && name.clientHeight > 0),
              width + "/" + font + " shows " + value);
      }
      for (const [row, block] of [[table.rows[1], width <= 560], [sessionRow, sessionBlock]]) {
        const mobile = row.querySelector(".mobile-age");
        const age = row.querySelector(".sample-age");
        check(mobile.textContent === "1 minute ago" && mobile.textContent === age.textContent &&
              (block ? mobile.clientHeight > 0 && !age.clientHeight : !mobile.clientHeight && age.clientHeight > 0),
              width + "/" + font + " shows one age for " + row.cells[0].textContent);
      }
      const active = sessionRow.nextElementSibling;
      const age = active.querySelector(sessionBlock ? ".mobile-age" : ".sample-age");
      check(age.textContent === "less than a minute ago", "The active session shows the longest age.");
      const parts = {name: active.querySelector(".path"), size: active.querySelector(".n").firstChild,
                     age, state: active.lastElementChild.firstChild};
      const boxes = [];
      for (const [label, node] of Object.entries(parts)) {
        const range = document.createRange();
        range.selectNodeContents(node);
        const box = range.getBoundingClientRect();
        check(box.width > 0 && box.height > 0, width + "/" + font + " shows " + label);
        for (const other of boxes) {
          check(box.right <= other.box.left || box.left >= other.box.right ||
                box.bottom <= other.box.top || box.top >= other.box.bottom,
                width + "/" + font + " " + label + " overlaps " + other.label);
        }
        boxes.push({label, box});
      }
      for (const name of names) {
        const label = width + " " + name.textContent;
        check(name.scrollWidth <= name.clientWidth && name.scrollHeight <= name.clientHeight, label + " fits.");
        const arrow = name.querySelector(".twist svg");
        if (!arrow) continue;
        const text = document.createRange();
        text.selectNodeContents(name.lastChild);
        const lines = [...text.getClientRects()].filter(rect => rect.width > 0)
          .filter((rect, i, parts) => !i || rect.top !== parts[i - 1].top);
        const icon = arrow.getBoundingClientRect();
        check(icon.top >= lines[0].top - 1 && icon.bottom <= lines[0].bottom + 1, label + " starts beside the arrow.");
        check(lines.every(line => Math.abs(line.left - lines[0].left) < 1), label + " keeps the same indent.");
      }
      for (const cell of document.querySelectorAll(".tree td.n, .tree td.sample-age, .sessions td.n, .sessions .count")) {
        check(cell.scrollWidth <= cell.clientWidth, width + " fits " + cell.textContent);
      }
      check(innerWidth === width && page.scrollWidth === page.clientWidth, width + "/" + font + " has no horizontal scroll.");
    }
  } catch (error) {
    failures.push(String(error));
  }
  await fetch("/results", {method: "POST", body: JSON.stringify(failures)});
})();
</script>"""
        page = self.page_html().replace("<body>", "<body>" + setup, 1).replace("void pageRefresh.refresh();", "", 1)
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>", 1).encode()), [[]])

    def test_the_size_filter_names_top_folders_only_and_other_opens_to_list_the_rest(self) -> None:
        # The user, 11-16: the size filter is for the top level only; the Other row opens.
        rows = self.rows(10 * GIB, ["/build/cargo"])
        self.assertEqual([(row["name"], row["depth"], row["kind"]) for row in rows], [
            ("/build/cargo", 0, "open"), ("1", 1, "shut"), ("2", 1, "leaf"), ("3", 1, "leaf"), ("4", 1, "leaf"),
            ("/build/paths", 0, "shut"), ("/build/small", 0, "leaf")])
        rows = self.rows(31 * GIB, ["other:/build", "/build/paths"])
        self.assertEqual([(row["name"], row["depth"], row["kind"], cast(int, row["size"]) // GIB, cast(int, row["parentSize"]) // GIB,
                           cast(int, row["start"]) // GIB)
                          for row in rows], [
            ("/build/cargo", 0, "shut", 60, 100, 0), ("Other · 2 folders", 0, "open", 33, 100, 60),
            ("/build/paths", 1, "open", 30, 33, 60), ("home", 2, "leaf", 2, 30, 60),
            ("/build/small", 1, "leaf", 3, 33, 90)])

    def test_each_row_starts_where_the_row_before_it_ends_inside_its_parent(self) -> None:
        rows = self.rows(GIB, ["/build/cargo", "/build/cargo/1"])
        debug = next(row for row in rows if row["name"] == "debug")
        self.assertEqual((debug["path"], debug["start"], debug["parentStart"]), ("/build/cargo/1/debug", 0, 0))
        top = [row for row in rows if row["depth"] == 0]
        self.assertEqual([row["start"] for row in top], [0, 60 * GIB, 90 * GIB])
        self.assertEqual(sum(cast(int, row["size"]) for row in top), 93 * GIB)

    def test_sizes_times_and_the_floor_note_use_the_page_text(self) -> None:
        calls = ("size(3 * GIB / 2)", "size(734 * GIB)", "size(2.6 * 1024 * GIB)", "size(300 * 1024 ** 2)", "share(1, 400)",
                 "age(30)", "age(60)", "age(7200)", "floorNote({floor: 300 * GIB, total: 1500 * GIB})",
                 "floorNote({floor: null, total: 1})")
        result = cast(list[str], self.run_page(f"[{', '.join(calls)}]"))
        self.assertEqual(result, ["1.5 GiB", "734 GiB", "2.6 TiB", "300 MiB", "<1%", "less than a minute ago",
                                  "1 minute ago", "2 hours ago", "Cleanup starts below 300 GiB free (20%).",
                                  "The cleanup floor is unknown."])

    def test_drive_state_explains_whether_sizes_are_available(self) -> None:
        unavailable = "Folder sizes are not available on this drive."
        older = "The last measure failed. The sizes below are from an earlier measure."
        unread: dict[str, object] = {"/build": {"bytes": 0, "measured_at": None}}
        measured: dict[str, object] = {**unread, "/build/empty": {"bytes": 0, "measured_at": NOW}}
        cases: tuple[tuple[str, dict[str, object], str | None, str | None], ...] = (
            ("ready", measured, None, None),
            ("walking", unread, None, "Folder sizes are being measured now."),
            ("error", {}, None, unavailable),
            ("error", unread, "Lost <file> & path...\nDetails", unavailable + " Cause: Lost <file> & path."),
            ("error", measured, None, older),
            ("error", measured, "Access denied", older + " Cause: Access denied."),
        )
        rendered = cast(list[str], self.run_drive("""
            result = input.cases.map(([state, folders, error]) => headHtml({
                mount: "/build", state, error, tree: sampleTree({path: "/build", folders})
            }));
        """, extra={"cases": cases}))
        for (state, folders, cause, expected), markup in zip(cases, rendered, strict=True):
            with self.subTest(state=state, folders=folders, cause=cause):
                card = ElementTree.fromstring(f"<section>{markup}</section>")
                self.assertEqual(card.findtext("p[@class='root-state']"), expected)

    def test_the_drive_bar_leaves_only_free_space_empty_and_meets_the_cleanup_mark(self) -> None:
        rendered = cast(list[str], self.run_drive("""
            result = [300, 200].map(free => headHtml({
                mount: "/", total: 1000 * GIB, used: (950 - free) * GIB, free: free * GIB, floor: 200 * GIB
            }));
        """))
        for markup, expected in zip(rendered, (70, 80), strict=True):
            card = ElementTree.fromstring(f"<section>{markup}</section>")
            fill = card.findall(".//div[@class='used']")[0].attrib["style"]
            mark = card.findall(".//div[@class='floor']")[0].attrib["style"]
            self.assertEqual(fill, f"width:{expected}.00%")
            if expected == 80:
                self.assertEqual(fill.removeprefix("width:"), mark.removeprefix("left:"))

    def test_the_slider_runs_on_a_log_scale_from_the_least_value_to_the_largest_top_folder(self) -> None:
        result = self.run_page("""(() => {
            const range = sliderRange(data.tree, data.settings);
            const limits = [0, SLIDER_STEPS / 2, SLIDER_STEPS].map(step => fromSlider(step, range));
            const precise = sliderRange(data.tree, {slider_min_gib: 1.04});
            const minimum = fromSlider(0, precise);
            const drive = sliderRange({children: [{size: 27 * GIB}]}, {slider_min_gib: 0.7});
            const sessions = sessionRange({sessions: [{size: 3 * GIB}]}, Math.ceil(0.7 * GIB));
            const uneven = fromSlider(SLIDER_STEPS, {...range, max: range.max + 1});
            const nearTib = 1023.99 * GIB;
            const largeRange = {...range, max: 2048 * GIB};
            const snapped = snapLimit(nearTib, largeRange);
            const boundary = snapLimit(999.99 * GIB, largeRange);
            const threeDigits = snapLimit(99.94 * GIB, largeRange);
            return {
                limits, labels: limits.map(limitLabel),
                positions: [toSlider(range.min, range), toSlider(range.max, range)],
                start: startLimit(range, data.settings),
                minimum: [minimum, limitLabel(minimum)],
                top: [fromSlider(SLIDER_STEPS, drive), sizeLimitAt(SLIDER_STEPS, sessions)],
                uneven: [uneven, limitLabel(uneven)],
                large: [limitLabel(nearTib), snapped, limitLabel(snapped), limitLabel(boundary),
                        limitLabel(999.94 * GIB), threeDigits, limitLabel(threeDigits)],
            };
        })()""")
        self.assertEqual(result, {
            "limits": [GIB, 7.75 * GIB, 60 * GIB],
            "labels": ["1.0 GiB", "7.75 GiB", "60 GiB"],
            "positions": [0, 1000],
            "start": 10 * GIB,
            "minimum": [1.04 * GIB, "1.04 GiB"],
            "top": [27 * GIB, 3 * GIB],
            "uneven": [60 * GIB + 1, "≈60 GiB"],
            "large": ["≈1.0 TiB", 1024 * GIB, "1.0 TiB", "0.98 TiB", "≈0.98 TiB", 99.9 * GIB, "99.9 GiB"],
        })

    def test_the_fault_shows_immediately_and_only_configured_hosts_keep_sizes(self) -> None:
        self.assert_status_scenario(r"""
let state='fault', available=false, free=41;
const saved={version:2,updated_at:now/1000,roots:[{path:'/',folders:{'/':{bytes:20,measured_at:1}}}]};
function render(){}
const fetch=async(url)=>url===DATA_FILE ? jsonReply({drives:[{mount:'/',free}]})
 : available ? jsonReply(saved) : jsonReply({size_report_state:state,last_report:saved},404);
START
(async()=>{
 await pageRefresh.refresh();
 if(parts.word.textContent!=='Live') throw new Error(`Expected Live, got ${parts.word.textContent}.`);
 if(repair.hidden || data.drives[0].tree.size!==20 || data.drives[0].free!==41)
  throw new Error('The fault shows with the last sizes and the current capacity.');
 if(!notice.hidden) throw new Error('The fault hides the service notice.');
 available=true;
 await pageRefresh.refresh();
 if(!repair.hidden) throw new Error('The fault clears when the report arrives.');
 available=false;
 state='no_setting';
 await pageRefresh.refresh();
 if(!repair.hidden || !measureButton.hidden || data.drives[0].tree || data.drives[0].free!==41)
  throw new Error('A host without a report path shows only capacity.');
 console.log('PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
""")

    def test_the_service_notice_replaces_a_walk_with_the_last_complete_sizes(self) -> None:
        self.assert_status_scenario(r"""
const report=(state,bytes)=>({version:2,updated_at:now/1000,roots:[
 {path:'/',state,folders:{'/':{bytes,measured_at:1}}}
]});
const saved=report('ready',20);
let live=report('walking',7), posts=0;
function render(){}
const fetch=async(url)=>{
 if(url===MEASURE) posts++;
 if(url===DATA_FILE) return jsonReply({drives:[{mount:'/',free:41}]});
 return live ? jsonReply(live) : jsonReply({size_report_state:'not_on_yet',last_report:saved},404);
};
START
(async()=>{
 await pageRefresh.refresh();
 if(data.drives[0].state!=='walking') throw new Error('The page shows the active walk.');
 live=null;
 setMeasuring({});
 await pageRefresh.refresh();
 if(notice.hidden || !repair.hidden || !measureButton.hidden || measuring || posts || data.drives[0].tree.size!==20)
  throw new Error('The service notice keeps the sizes and stops the measure.');
 if(data.drives[0].state!=='ready') throw new Error('The saved sizes replace the active walk.');
 live=saved;
 await pageRefresh.refresh();
 if(!notice.hidden || measureButton.hidden) throw new Error('A report restores the button and hides the notice.');
 console.log('PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
""")

    def test_the_status_line_keeps_old_sizes_and_recovers_after_timeout_or_refusal(self) -> None:
        self.assert_status_scenario(r"""
const failures=[],check=(value,label)=>{if(!value) failures.push(label);};
let fileAt=now/1000-4200, walkedAt=fileAt, refuse=false, readsFail=false;
const root=()=>({path:'/build',state:'ready',walked_at:walkedAt,error:null,folders:{}});
const posts=[];
function render(){}
const fetch=async(url,options)=>{
 if(url===DATA_FILE) return {ok:false,status:404};
 if(url===MEASURE){
  posts.push(options.body);
  if(refuse) return jsonReply({reason:'Measure refused.'}, 503);
  return jsonReply({updated_at:fileAt,roots:[root()],failures:[]});
 }
 if(readsFail) return {ok:false,status:502};
 return jsonReply({version:2,updated_at:fileAt,render_seconds:.03,roots:[root()]});
};
START
(async()=>{
 await pageRefresh.refresh();
 check(posts.length===1 && posts[0]==='', 'Stale data requests a walk.');
 check(line.dataset.state==='Live' && parts.age.textContent.includes('70 min ago'), 'The old data age stays visible.');
 fileAt=now/1000;
 walkedAt=fileAt;
 await pageRefresh.refresh();
 check(line.dataset.state==='Live' && !measureButton.disabled,'A new walk restores Live and enables the button.');
 await measureButton.press();
 check(measureButton.disabled && posts[1]==='force=1','The button requests a walk even with fresh data.');
 check(measureLabel.textContent==='Measuring' && measureButton['aria-busy']==='true' && !parts.reason.textContent,
       'The button shows Measuring and the status line has no measure text.');
 await measureButton.press();
 check(posts.length===2,'A pending walk prevents another request.');
 readsFail=true;
 await pageRefresh.refresh();
 check(line.dataset.state==='Failed' && parts.reason.textContent==='HTTP 502','A failed read keeps its reason.');
 advanceTime((settings.wait_seconds+1)*1000);
 check(!measureButton.disabled && !measureIssue.hidden && measureIssue.textContent==='The measure did not finish.',
       'A timeout restores the button and gives its reason.');
 check(measureLabel.textContent==='Measure now' && measureButton['aria-busy']==='false','A timeout stops the icon.');
 readsFail=false;
 fileAt=now/1000;
 await pageRefresh.refresh();
 refuse=true;
 await measureButton.press();
 check(!measureButton.disabled && !measureIssue.hidden && measureIssue.textContent==='Measure refused.',
       'A refusal restores the button and gives its reason.');
 check(line.dataset.state==='Live','The refusal keeps the available report.');
 if(failures.length) throw new Error(failures.join('\n'));
 console.log('PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
""")

    def test_a_late_reply_cannot_restore_a_timed_out_request(self) -> None:
        self.assert_status_scenario(r"""
const fileAt=now/1000;
let answer;
function render(){}
const fetch=async(url)=>{
 if(url===MEASURE) return new Promise(resolve=>{answer=resolve;});
 if(url===DATA_FILE) return {ok:false,status:404};
 return jsonReply({version:2,updated_at:fileAt,render_seconds:.01,roots:[]});
};
START
(async()=>{
 await pageRefresh.refresh();
 const request=measureButton.press();
 advanceTime((settings.wait_seconds+1)*1000);
 answer(jsonReply({updated_at:fileAt,roots:[
  {path:'/build',state:'ready',walked_at:fileAt,error:null}
 ],failures:[]}));
 await request;
 if(measureButton.disabled || measureIssue.hidden || measureIssue.textContent!=='The measure did not finish.')
  throw new Error('A late reply must leave the timeout visible.');
 console.log('PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
""")

    def test_a_repeated_error_without_an_attempt_id_leaves_the_result_unconfirmed(self) -> None:
        self.assert_status_scenario(r"""
const baseline=now/1000;
let fileAt=baseline;
const root={path:'/build',state:'error',walked_at:null,error:'The root could not be read.',folders:{}};
function render(){}
const fetch=async(url)=>{
 if(url===MEASURE) return jsonReply({updated_at:baseline,roots:[root],failures:[]});
 if(url===DATA_FILE) return {ok:false,status:404};
 return jsonReply({version:2,updated_at:fileAt,roots:[root]});
};
START
(async()=>{
 await pageRefresh.refresh();
 await measureButton.press();
 fileAt++;
 await pageRefresh.refresh();
 if(!measureButton.disabled) throw new Error('A new report time does not prove the error came from a new attempt.');
 advanceTime((settings.wait_seconds+1)*1000);
 if(measureButton.disabled || measureIssue.hidden || measureIssue.textContent!=='The measure result could not be confirmed.')
  throw new Error('An unchanged error must leave the result unconfirmed.');
 console.log('PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
""")

    def test_a_measure_requires_a_report_newer_than_the_server_baseline(self) -> None:
        self.assert_status_scenario(r"""
const baseline=now/1000;
const root=attempt=>({path:'/build',state:'ready',walked_at:baseline,error:null,attempt_id:attempt,folders:{}});
let report={version:2,updated_at:baseline-1,publication_ns:'1796750000000000000',roots:[root(3)]};
function render(){}
const fetch=async(url)=>{
 if(url===MEASURE) return jsonReply({
  updated_at:baseline,publication_ns:'1796750000000000002',roots:[root(2)],failures:[]
 });
 if(url===DATA_FILE) return {ok:false,status:404};
 return jsonReply(report);
};
START
(async()=>{
 await pageRefresh.refresh();
 await measureButton.press();
 if(!measureButton.disabled) throw new Error('The previously displayed report cannot complete a new measure.');
 report={...report,updated_at:baseline,publication_ns:'1796750000000000001'};
 await pageRefresh.refresh();
 if(!measureButton.disabled) throw new Error('An older publication in the same second cannot complete the measure.');
 report={...report,publication_ns:'1796750000000000002',roots:[root(2)]};
 await pageRefresh.refresh();
 if(!measureButton.disabled) throw new Error('The baseline attempt cannot complete the measure.');
 report={...report,publication_ns:'1796750000000000003',roots:[root(3)]};
 await pageRefresh.refresh();
 if(measureButton.disabled) throw new Error('A new attempt in a later publication can complete the measure in the same second.');
 console.log('PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
""")

    def test_measure_now_finishes_when_the_joined_walk_ends(self) -> None:
        for state in ("ready", "error"):
            with self.subTest(state=state):
                self.assert_status_scenario(r"""
const baseline=now/1000;
const walking={path:'/build',state:'walking',walked_at:null,error:null,attempt_id:2,folders:{}};
let report={version:2,updated_at:baseline,publication_ns:'1796750000000000002',roots:[walking]};
function render(){}
const fetch=async(url)=>{
 if(url===MEASURE) return jsonReply({...report,failures:[]});
 if(url===DATA_FILE) return {ok:false,status:404};
 return jsonReply(report);
};
START
(async()=>{
 await pageRefresh.refresh();
 await measureButton.press();
 if(!measureButton.disabled) throw new Error('Measure now must wait for the active walk.');
 report={...report,publication_ns:'1796750000000000003'};
 await pageRefresh.refresh();
 if(!measureButton.disabled) throw new Error('A later report of the active walk must leave the request pending.');
 const state=FINISHED_STATE;
 report={...report,roots:[{...walking,state,walked_at:state==='ready'?baseline:null,
   error:state==='error'?'The root could not be read.':null}]};
 await pageRefresh.refresh();
 if(measureButton.disabled) throw new Error(`The joined walk must complete the request when it ends in ${state}.`);
 console.log('PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
""".replace("FINISHED_STATE", json.dumps(state)))

    def test_measure_now_requires_new_terminal_evidence(self) -> None:
        cases = (
            ("ready", "ready", 1, 2),
            ("error", "error", 1, 2),
            ("ready", "ready", 1, 1),
            ("ready", "ready", 2, 1),
            ("ready", "error", 1, 1),
            ("error", "error", 1, 1),
        )
        for first_state, next_state, first_id, next_id in cases:
            with self.subTest(first_state=first_state, next_state=next_state, first_id=first_id, next_id=next_id):
                self.assert_status_scenario(r"""
const [firstState,nextState,firstId,nextId]=WALK;
const baseline=now/1000-2;
const nextReportTime=firstId>nextId?baseline:baseline+1;
const readError='The root could not be read.';
const nextError=firstId===nextId?'The root could not be opened.':readError;
const root={path:'/build',state:firstState,attempt_id:firstId,walked_at:firstState==='ready'?baseline-1:null,
  error:firstState==='error'?readError:null,folders:{}};
const terminal=walkedAt=>({...root,state:nextState,attempt_id:nextId,
  walked_at:nextState==='ready'?walkedAt:null,
  error:nextState==='error'?nextError:null});
let report={version:2,updated_at:baseline,publication_ns:'1796750000000000001',render_seconds:.01,roots:[root]};
function render(){}
const fetch=async(url)=>{
 if(url===MEASURE) return jsonReply({...report,failures:[]});
 if(url===DATA_FILE) return {ok:false,status:404};
 return jsonReply(report);
};
START
(async()=>{
 await pageRefresh.refresh();
 await measureButton.press();
 if(firstId===nextId){
  report={...report,publication_ns:'1796750000000000002',roots:[terminal(baseline)]};
  await pageRefresh.refresh();
  if(!measureButton.disabled) throw new Error('A reused ID needs a newer report time.');
 }
 report={...report,updated_at:nextReportTime,publication_ns:'1796750001000000001',roots:[root]};
 await pageRefresh.refresh();
 if(!measureButton.disabled) throw new Error('A republished result must leave the request pending.');
 report={...report,publication_ns:'1796750001000000002',
   roots:[{...root,state:'walking',attempt_id:nextId}]};
 await pageRefresh.refresh();
 if(!measureButton.disabled) throw new Error('An active walk must leave the request pending.');
 report={...report,publication_ns:'1796750001000000003',roots:[terminal(nextReportTime)]};
 await pageRefresh.refresh();
 if(measureButton.disabled || parts.word.textContent!=='Live')
  throw new Error(`The new ${nextState} result must complete Measure now.`);
 console.log('PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
""".replace("WALK", json.dumps((first_state, next_state, first_id, next_id))))

    def test_a_lower_attempt_without_a_newer_walk_requires_a_newer_report_time(self) -> None:
        restart = (FIXTURES / "restart.json").read_text()
        self.assert_status_scenario(r"""
const restart=RESTART_REPORT;
const baseline=restart.updated_at-1;
const root={...restart.roots[0],attempt_id:3,walked_at:baseline};
let report={...restart,updated_at:baseline,publication_ns:'1796750029000000001',roots:[root]};
function render(){}
const fetch=async(url)=>{
 if(url===MEASURE) return jsonReply({...report,failures:[]});
 if(url===DATA_FILE) return {ok:false,status:404};
 return jsonReply(report);
};
START
(async()=>{
 await pageRefresh.refresh();
 await measureButton.press();
 const failedRoot={...restart.roots[0],state:'error',walked_at:null,error:'The root could not be read.'};
 report={...report,publication_ns:'1796750029000000002',roots:[failedRoot]};
 await pageRefresh.refresh();
 if(!measureButton.disabled) throw new Error('A lower ID in the baseline second does not prove a restart.');
 report={...restart,roots:[{...failedRoot,state:'walking',error:null}]};
 await pageRefresh.refresh();
 if(!measureButton.disabled) throw new Error('The first walk after restart must finish.');
 report={...restart,roots:[failedRoot]};
 await pageRefresh.refresh();
 if(measureButton.disabled) throw new Error('The completed first walk after restart must finish the request.');
 console.log('PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
""".replace("RESTART_REPORT", restart))

    def test_the_measure_distinguishes_adjacent_unsigned_64_bit_attempt_ids(self) -> None:
        self.assert_status_scenario(r"""
const baseline=now/1000;
const root=(attempt_id)=>({path:'/build',state:'ready',walked_at:baseline,error:null,folders:{},attempt_id});
let report={version:2,updated_at:baseline,roots:[root(JSON.rawJSON('18446744073709551614'))]};
function render(){}
const fetch=async(url)=>{
 if(url===MEASURE) return jsonReply({...report,failures:[]});
 if(url===DATA_FILE) return {ok:false,status:404};
 return jsonReply(report);
};
START
(async()=>{
 await pageRefresh.refresh();
 await measureButton.press();
 report={...report,updated_at:baseline+1,roots:[root(JSON.rawJSON('18446744073709551615'))]};
 await pageRefresh.refresh();
 if(measureButton.disabled) throw new Error('The next unsigned 64-bit attempt must complete the measure.');
 console.log('PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
""")

    def test_the_loader_rejects_invalid_attempt_ids(self) -> None:
        self.assert_status_scenario(r"""
const baseline=now/1000;
const root={path:'/build',state:'ready',walked_at:baseline,error:null,folders:{},attempt_id:0};
function render(){}
const fetch=async(url)=>{
 if(url===DATA_FILE) return {ok:false,status:404};
 return jsonReply({version:2,updated_at:baseline,render_seconds:.01,roots:[root]});
};
START
(async()=>{
 await pageRefresh.refresh();
 if(line.dataset.state!=='Live') throw new Error('A zero attempt ID is valid.');
 for(const value of ['1',true,false,-1,null,JSON.rawJSON('1.0'),JSON.rawJSON('18446744073709551616')]){
  root.attempt_id=value;
  await pageRefresh.refresh();
  if(line.dataset.state!=='Failed' || parts.reason.textContent!=='Invalid attempt ID in the size report.')
   throw new Error('An invalid attempt ID must fail the read.');
 }
 console.log('PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
""")

    def assert_status_scenario(self, scenario: str) -> None:
        with tempfile.TemporaryDirectory() as directory:
            page = disks_page.publish(Path(directory), SETTINGS).read_text()
        match = re.search(r'data-status-options="([^"]+)"', page)
        assert match is not None
        environment = test_page_frame.PageStatusTests.environment(html.unescape(match[1])) + """
const settingsText=SETTINGS;
const measureLabel={textContent:'Measure now'};
const measureButton={disabled:false,setAttribute(key,value){this[key]=value;},querySelector:()=>measureLabel,addEventListener:(key,run)=>{
 measureButton.press=()=>measureButton.disabled ? undefined : run({currentTarget:measureButton});
}};
const measureIssue={hidden:true,textContent:''};
const repair={hidden:true};
const notice={hidden:true};
const elements={'measure-now':measureButton,'measure-failure':measureIssue,'disks-repair':repair,'disks-not-on':notice};
document.getElementById=key=>elements[key] || {textContent:JSON.stringify(settingsText)};
const localStorage={getItem:()=>null};
const jsonReply=(value,status=200)=>new Response(JSON.stringify(value),{status});
""".replace("SETTINGS", json.dumps(SETTINGS))
        functions = page[page.index("const GIB ="):page.index("const updateSessions =")]
        start = re.search(r'const pageRefresh=createPageRefresh.*?(?=void pageRefresh.refresh\(\);)', page, re.DOTALL)
        assert start is not None
        scenario = scenario.replace("START", start[0])
        node = shutil.which("node") or str(next(Path("/nix/store").glob("*nodejs*/bin/node")))
        script = environment + functions + page_frame.REFRESH_SCRIPT + page_frame.ACTION_STATUS_SCRIPT + scenario
        done = subprocess.run([node, "--unhandled-rejections=strict", "-"], input=script,
                              capture_output=True, text=True, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "PASS"), done.stderr)

    def test_publish_writes_the_page_only_when_its_content_changes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            page = disks_page.publish(Path(directory), SETTINGS)
            os.utime(page, (0, 0))
            _ = disks_page.publish(Path(directory), SETTINGS)
            self.assertEqual(page.stat().st_mtime, 0)
            _ = disks_page.publish(Path(directory), {**SETTINGS, "poll_seconds": 6})
            self.assertNotEqual(page.stat().st_mtime, 0)

    def test_the_sessions_card_shows_every_session_and_a_size_filter_joins_the_smaller_ones(self) -> None:
        # The user, 11-16: "sessions should show all sessions and have a filter that limits the minimum size - like disks".
        self.assertRegex(self.page_html(), r'id="cards">\s*<section[^>]+id="sessions"[^>]*></section>')

        def cells(limit: int) -> list[str]:
            html = cast(str, self.run_page(f"sessionRows({json.dumps(SESSIONS)}, sessionsAtLeast({json.dumps(SESSIONS)}, {limit}))"))
            rows = cast(list[str], re.findall(r"<tr[^>]*>(.*?)</tr>", html))
            return ["|".join(part for part in re.split(r"<[^>]+>", row)
                             if part.strip() and not part.endswith(" ago")) for row in rows]

        self.assertEqual(cells(0), ["fps|28 GiB|run, center-shot |(unsaved work)|2 folders|running", "lfo|7.0 GiB|—|ended",
                                    "demo|1.0 GiB|&lt;scratch&gt;|running", "&lt;b&gt;|0 MiB|—|—", "sdlc|—|—|running"])
        self.assertEqual(cells(5 * GIB), ["fps|28 GiB|run, center-shot |(unsaved work)|2 folders|running",
                                          "lfo|7.0 GiB|—|ended", "3 smaller|1.0 GiB"])
        html = cast(str, self.run_page(f"sessionRows({json.dumps(SESSIONS)}, sessionsAtLeast({json.dumps(SESSIONS)}, 0))"))
        self.assertEqual(re.findall(r'<td class="held">(.*?)</td>', html), [
            '<div class="line"><span class="names">run, center-shot <span class="dim">(unsaved work)</span></span>'
            + '<span class="count">2 folders</span></div>',
            '<span class="dim">—</span>',
            '<div class="line"><span class="names">&lt;scratch&gt;</span></div>',
            '<span class="dim">—</span>',
            '<span class="dim">—</span>',
        ])
        self.assertEqual(re.findall(r'<i style="width:([0-9.]+)%">', html), ["100.0", "25.0", "3.6"])
        self.assertEqual(re.findall(r'data-tip="([^"]*)"', cast(str, self.run_page(f"sessionRows({json.dumps(SESSIONS)}, sessionsAtLeast({json.dumps(SESSIONS)}, {5 * GIB}))"))),
                         ["session:fps", "session:lfo", "smaller:sessions"])
        self.assertEqual(self.run_page(f"[sessionRange({json.dumps(SESSIONS)}), sizeLimitAt(0, {{min: 1, max: 2}})]"),
                         [{"min": GIB, "max": 28 * GIB}, 0])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_empty_folder_size_filter_keeps_the_other_row_and_resets_the_limit(self) -> None:
        small = folder("hana", GIB // 2)
        small_folders = [small, folder("nate", GIB // 2)]
        trees = {
            "empty": folder("/build", GIB, small_folders),
            "single": folder("/build", GIB // 2, [small]),
            "minimum": folder("/build", 62 * GIB, [folder("cargo", 60 * GIB), folder("exact", GIB), *small_folders]),
        }
        probe = r'''<script>
const failures=[];
try{
 const card=document.createElement('section');document.body.append(card);
 const trees=TREES;
 const update=driveView(card);
 const showTree=tree=>update({mount:'/build',tree,total:100*GIB,used:tree.size,free:100*GIB-tree.size,floor:null});
 showTree(trees.empty);
 const empty=card.querySelector('table > [data-empty-result]');
 const other=card.querySelector('[data-path^="other:"]');
 if(empty?.querySelector('[role="status"]').textContent!=='No folder matches the 1.0 GiB minimum size.' || !other)
  failures.push('The empty row names the size filter and keeps Other.');
 other.click();
 if(!card.querySelector('[data-empty-result]') || !card.querySelector('.tree td.path[title="/build/hana"]'))
  failures.push('The empty row stays visible when Other shows its folders.');
 empty.querySelector('[data-reset-empty-filters]').click();
 const slider=card.querySelector('input');
 if(card.querySelector('[data-empty-result], [data-path^="other:"]') ||
  card.querySelectorAll('.tree tbody tr > td.path').length!==2 || slider.value!=='0' ||
  card.querySelector('.end.low').textContent!=='any' || document.activeElement!==slider)
  failures.push('Show all items names every folder and focuses the slider.');

 showTree(trees.single);
 slider.value='1';
 slider.dispatchEvent(new Event('input'));
 if(card.querySelector('output').textContent!=='1.0 GiB' ||
  card.querySelector('.tree tbody tr > td.path')?.textContent!=='/build/hana' ||
  card.querySelector('[data-empty-result]'))
  failures.push('The only folder stays visible below the minimum size.');

 showTree(trees.minimum);
 slider.value='1';
 slider.dispatchEvent(new Event('input'));
 if(card.querySelector('output').textContent!=='1.0 GiB' ||
  !card.querySelector('.tree td.path[title="/build/exact"]'))
  failures.push('Step 1 keeps the folder at the exact minimum size visible.');
}catch(error){failures.push(String(error));}
fetch('/results',{method:'POST',body:JSON.stringify(failures)});
</script>'''.replace("TREES", json.dumps(trees))
        self.assertEqual(firefox_probe_results(self.page_html().replace("</body>", probe + "</body>", 1).encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_session_rows_and_the_full_tooltip_show_in_the_browser(self) -> None:
        held: list[dict[str, object]] = [
            {"name": f"scratch/phase-review-{index:02d}/long-folder-name-for-the-layout-check",
             "task": "phase:disksdesign/1", "ended": index % 2 == 0} for index in range(40)]
        reading = json.dumps({"version": 2, "updated_at": NOW, "render_seconds": .01, "roots": [],
                              "sessions": {"root": "/session", "sessions": [
                                  session("report", 28 * GIB, "running", held),
                                  {**session("x" * 40, 9 * GIB, "ended"), "measured_at": NOW - 600}]}}).encode()
        probe = """
async function checkSessionLayout() {
  const failures = [];
  const check = (passed, detail) => { if (!passed) failures.push(detail); };
  const bounds = element => element.getBoundingClientRect();
  const close = (first, second) => Math.abs(first - second) < 1;
  try {
    check(matchMedia('(prefers-color-scheme: dark)').matches, 'Firefox uses the dark color scheme.');
    const rows = [...document.querySelectorAll('.sessions tbody tr')];
    check(rows.length === 2, 'The Sessions card shows both rows.');
    const cell = rows[0].querySelector('.held');
    if (innerWidth === 1440) {
      const cards = bounds(document.querySelector('#cards'));
      const sessions = bounds(document.querySelector('#sessions'));
      check(close(sessions.left, cards.left) && close(sessions.right, cards.right),
            'The Sessions card uses the full width.');
      const count = rows[0].querySelector('.count');
      const names = rows[0].querySelector('.names');
      check(count.textContent === '40 folders' && close(bounds(count).right, bounds(cell).right),
            'The count is at the right edge of the cell.');
      check(getComputedStyle(names).textOverflow === 'ellipsis',
            'The cell shortens the list with an ellipsis.');
    }
    if (innerWidth === 390) {
      const row = rows[1];
      const name = row.querySelector('.path');
      const size = row.querySelector('.n');
      const age = row.querySelector('.mobile-age');
      const lines = node => {
        const range = document.createRange();
        range.selectNodeContents(node);
        return range.getClientRects().length;
      };
      check(name.scrollWidth <= name.clientWidth && name.scrollHeight <= name.clientHeight
            && bounds(name).right <= bounds(size).left, 'The full name fits beside the size.');
      check(lines(size.firstChild) === 1 && lines(age.firstChild) === 1 && size.scrollWidth <= size.clientWidth,
            'The size and age each fit on one line.');
      check(!row.querySelector('.held').clientHeight && close(bounds(row).bottom, bounds(row.lastElementChild).bottom),
            'The row ends after the state when no folder is held.');
    }
    rows[0].scrollIntoView({block: 'center'});
    rows[0].dispatchEvent(new PointerEvent('pointermove', {
      bubbles: true, pointerType: 'mouse', clientX: bounds(cell).left, clientY: bounds(cell).top + 8
    }));
    const tip = document.querySelector('#tip.on');
    const folders = [...tip.querySelectorAll('dt')].slice(2);
    const box = bounds(tip);
    check(innerHeight === 900 && box.top >= 0 && box.bottom <= innerHeight,
          'The tooltip fits in the 900 px window. Bounds: ' + JSON.stringify(box));
    check(box.left >= 0 && box.right <= innerWidth, 'The tooltip fits the window width.');
    check(folders.every((folder, index) => {
      const details = folder.nextElementSibling;
      const state = index % 2 === 0 ? 'unsaved work' : 'held';
      const number = String(index).padStart(2, '0');
      return folder.textContent === 'scratch/phase-review-' + number + '/long-folder-name-for-the-layout-check'
        && details.textContent === state + ' · Task phase:disksdesign/1'
        && Number(getComputedStyle(details).opacity) < 1;
    }), 'Every displayed folder name has its dim details.');
    const summary = tip.querySelector('dl').lastElementChild;
    check(summary.textContent === '+' + (40 - folders.length) + ' more folders'
      && Number(getComputedStyle(summary).opacity) < 1, 'A dim last line gives the number of omitted folders.');
    if (innerWidth === 1440) {
      check(folders.length === 30 && folders.every(folder =>
        close(bounds(folder).top, bounds(folder.nextElementSibling).top)),
        'The tooltip shows the first 30 folders, each in line with its details.');
    } else {
      check(folders.length > 0 && folders.length <= 30, 'The phone tooltip shows at most 30 folders.');
    }
  } catch (error) {
    failures.push(String(error));
  }
  await fetch('/results', {method: 'POST', body: JSON.stringify({width: innerWidth, failures})});
}
"""
        page = self.page_html().replace("void pageRefresh.refresh();",
            "void pageRefresh.refresh().then(checkSessionLayout);" + probe)
        page_bytes = (page.replace("<body>", f"<body><script>Date.now = () => {NOW * 1000};</script>", 1)
                      .replace("</body>", '<img hidden src="/complete"></body>').encode())
        results: list[object] = []
        complete = threading.Event()

        class LayoutProbe(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/":
                    body, mime = page_bytes, "text/html; charset=utf-8"
                elif self.path == "/sizes.json":
                    body, mime = reading, "application/json"
                elif self.path == "/complete":
                    _ = complete.wait(test_hang_guard.TEST_HANG_GUARD_SECS)
                    self.send_error(404)
                    return
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.end_headers()
                _ = self.wfile.write(body)

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == "/results":
                    results.append(cast(object, json.loads(body)))
                    self.send_response(204)
                    self.end_headers()
                    complete.set()
                else:
                    self.send_error(404)

            @override
            def log_message(self, format: str, *args: object) -> None:
                pass

        with tempfile.TemporaryDirectory() as directory, ThreadingHTTPServer(("127.0.0.1", 0), LayoutProbe) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
            thread.start()
            try:
                for width in (1440, 390):
                    with self.subTest(width=width):
                        results.clear()
                        complete.clear()
                        profile = Path(directory) / f"profile-{width}"
                        profile.mkdir()
                        _ = (profile / "user.js").write_text('user_pref("ui.systemUsesDarkTheme", 1);\n')
                        done = run_process_group(
                            ["firefox", "--headless", "--no-remote", "--profile", str(profile),
                             "--window-size", f"{width},900", "--screenshot", str(profile / "disks.png"),
                             f"http://127.0.0.1:{server.server_port}/"],
                            timeout=45)
                        self.assertEqual(done.returncode, 0, done.stderr)
                        self.assertEqual(results, [{"width": width, "failures": []}])
            finally:
                server.shutdown()
                thread.join(test_hang_guard.TEST_HANG_GUARD_SECS)

    def test_the_sessions_filter_keeps_its_card_and_limit_across_new_data(self) -> None:
        result = cast(dict[str, object], self.run_drive("""
            const card = new Element();
            const update = sessionsView(card);
            update(input.sessions);
            const slider = card.querySelector("input"), rows = () => card.querySelector("tbody").innerHTML.split("<tr").length - 1;
            const all = [rows(), card.querySelector("output").textContent];
            slider.value = "1000";
            slider.fire("input");
            const top = [rows(), card.querySelector("output").textContent];
            update({...input.sessions, sessions: input.sessions.sessions.slice(1)});
            result = {writes: card.writes, sameSlider: card.querySelector("input") === slider, all, top,
                      after: [rows(), card.querySelector("output").textContent]};
            // Sessions that all fall below the measure's least folder leave no range; the filter shows every session.
            update({...input.sessions, sessions: input.sessions.sessions.slice(3)});
            result.small = [rows(), card.querySelector("output").textContent, slider.disabled];
            update({...input.sessions, sessions: []});
            result.empty = card.innerHTML.includes("No tracked session folders.");
        """, extra={"sessions": SESSIONS}))
        self.assertEqual(result, {"writes": 1, "sameSlider": True, "all": [5, "any size"], "top": [2, "28 GiB"],
                                  "after": [2, "7.0 GiB"], "small": [2, "any size", True], "empty": True})

    def test_session_rows_and_title_have_tooltips(self) -> None:
        result = cast(dict[str, str], self.run_drive("""
            sessionReport = input.sessions;
            sessionLimit = 5 * GIB;
            const text = html => html.replace(/<[/](dt|dd)>/g, "|").replace(/<[^>]+>/g, "");
            result = {sessions: text(tipFor("about:sessions")), session: text(tipFor("session:fps")),
                      smaller: text(tipFor("smaller:sessions")), gone: tipFor("session:gone")};
        """, extra={"sessions": SESSIONS}))
        self.assertIn("A session folder holds the temporary files of one Claude session", result["sessions"])
        self.assertEqual(result["session"], "fps|running|Size|28 GiB|run|held · Task phase:fps/3|center-shot|unsaved work · Task phase:fps/3|")
        self.assertEqual(result["smaller"], "3 smaller sessions|1.0 GiB|Each is below 5.0 GiB. Move the size filter to the left to show them.|")
        self.assertEqual(result["gone"], "")

    def test_a_slider_step_a_toggle_and_new_data_keep_the_card_so_a_drag_goes_on(self) -> None:
        # The browser ends a drag when the slider it moves leaves the page.
        result = cast(dict[str, object], self.run_drive("""
            const card = new Element();
            const drive = {mount: "/build", tree: input.tree, total: 200 * GIB, used: 100 * GIB, free: 100 * GIB, floor: null};
            const update = driveView(card);
            update(drive);
            const slider = card.querySelector("input"), body = () => card.querySelector("tbody");
            const rows = () => body().innerHTML.split("<tr").length - 1;
            const shut = rows();
            body().fire("click", {target: {closest: () => ({dataset: {path: "/build/cargo"}})}});
            const afterToggle = rows();
            slider.value = "1000";
            slider.fire("input");
            update({...drive, free: 90 * GIB});
            result = {writes: card.writes, sameSlider: card.querySelector("input") === slider, output: card.querySelector("output").textContent,
                      rows: [shut, afterToggle, rows()]};
        """))
        self.assertEqual(result, {"writes": 1, "sameSlider": True, "output": "60 GiB", "rows": [3, 7, 6]})

    def test_open_rows_stay_open_across_a_reload_until_their_folder_is_gone(self) -> None:
        # The user, 11-16: "disks should start out collapsed and should remember it's collapse points as long as they are
        # still valid between data updates and page refreshes".
        load = """
            const card = new Element();
            data = {version: 2, drives: [{mount: "/build", tree: input.tree, total: 200 * GIB, used: 100 * GIB, free: 100 * GIB, floor: null}]};
            driveView(card)(data.drives[0]);
            const shown = () => [...card.querySelector("tbody").innerHTML.matchAll(/aria-expanded="true" data-path="([^"]*)"/g)].map(m => m[1]);
        """
        first = cast(dict[str, object], self.run_drive(load + """
            const closed = shown();
            card.querySelector("tbody").fire("click", {target: {closest: () => ({dataset: {path: "/build/cargo"}})}});
            result = {closed, open: shown(), storage: localStorage.getItem(OPEN_KEY)};
        """))
        self.assertEqual((first["closed"], first["open"]), ([], ["/build/cargo"]))
        second = cast(dict[str, object], self.run_drive(load + """
            const reloaded = shown();
            data.drives[0].tree = {...input.tree, children: input.tree.children.filter(child => child.name !== "cargo")};
            forgetGone();
            result = {reloaded, storage: JSON.parse(localStorage.getItem(OPEN_KEY))};
        """, storage=cast(str, first["storage"])))
        self.assertEqual(second, {"reloaded": ["/build/cargo"], "storage": {"folders": []}})
        # A joined name, a folder named "|other", and a gone folder on a drive inside a drive with no tree.
        drives = [{"mount": "/", "tree": None},
                  {"mount": "/build", "tree": folder("/build", 2 * GIB, [folder("cargo/project", GIB), folder("|other", GIB)])}]
        paths = ["/build/cargo/project", "/build/|other", "other:/build", "/build/gone", "/home/kept", "other:/"]
        kept = self.run_page(f"[...knownFolders({json.dumps(drives)}, {json.dumps(paths)})]")
        self.assertEqual(kept, ["/build/cargo/project", "/build/|other", "other:/build", "/home/kept", "other:/"])

    def run_drive(self, script: str, storage: str | None = None, extra: dict[str, object] | None = None,
                  page: str | None = None) -> object:
        """Run the page code on a fake document: each element counts its innerHTML writes and keeps its listeners."""
        html = self.page_html() if page is None else page
        functions = html[html.index("const GIB ="):html.index("const updateSessions =")]
        fake = ("""
            const input = JSON.parse(require("fs").readFileSync(0, "utf8"));
            class Element {
              constructor() { this.listeners = {}; this.parts = new Map(); this.html = ""; this.writes = 0; this.textContent = ""; this.value = ""; }
              set innerHTML(html) { this.html = html; this.writes += 1; this.parts.clear(); }
              get innerHTML() { return this.html; }
              querySelector(selector) { if (!this.parts.has(selector)) this.parts.set(selector, new Element()); return this.parts.get(selector); }
              querySelectorAll() { return []; }
              contains() { return false; }
              addEventListener(type, listener) { (this.listeners[type] ||= []).push(listener); }
              fire(type, event = {}) { for (const listener of this.listeners[type] || []) listener(event); }
              focus() {}
            }
            const document = {activeElement: null, getElementById: () => ({textContent: JSON.stringify(input.settings)})};
            const CSS = {escape: text => text};
            const saved = new Map(input.storage == null ? [] : [["disks-open", input.storage]]);
            const localStorage = {getItem: key => saved.has(key) ? saved.get(key) : null, setItem: (key, value) => saved.set(key, value)};
            let result = null;
        """)
        javascript = fake + record_table.EMPTY_RESULT_SCRIPT + functions + script + "\nPromise.resolve(result).then(value => process.stdout.write(JSON.stringify(value)));\n"
        executable = shutil.which("node") or str(next(Path("/nix/store").glob("*nodejs*/bin/node")))
        with tempfile.TemporaryDirectory() as directory:
            node_script = Path(directory) / "drive.cjs"
            _ = node_script.write_text(javascript, encoding="utf-8")
            completed = subprocess.run(
                [executable, str(node_script)],
                input=json.dumps({"tree": TREE, "settings": SETTINGS, "storage": storage, **(extra or {})}),
                text=True, capture_output=True, timeout=test_hang_guard.TEST_HANG_GUARD_SECS, check=False,
            )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        return cast(object, json.loads(completed.stdout))

    def rows(self, limit: int, opened: list[str]) -> list[dict[str, object]]:
        return cast(list[dict[str, object]], self.run_page(
            f"treeRows(data.tree, '/build', {{limit: {limit}, opened: new Set({json.dumps(opened)})}})"))

    def page_html(self) -> str:
        """The published page, with the shared step tooltip code in place."""
        with tempfile.TemporaryDirectory() as directory:
            return disks_page.publish(Path(directory), SETTINGS).read_text()

    def run_page(self, expression: str) -> object:
        html = self.page_html()
        functions = html[html.index("const GIB ="):html.index("const settings =")]
        javascript = functions + "\nconst data = JSON.parse(require('fs').readFileSync(0, 'utf8')); const settings = data.settings;\n" + (
            "process.stdout.write(JSON.stringify(" + expression + "));\n")
        executable = shutil.which("node") or str(next(Path("/nix/store").glob("*nodejs*/bin/node")))
        result = subprocess.run([executable, "-e", javascript], input=json.dumps({"tree": TREE, "settings": SETTINGS}),
                                text=True, capture_output=True, timeout=test_hang_guard.TEST_HANG_GUARD_SECS, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return cast(object, json.loads(result.stdout))


if __name__ == "__main__":
    _ = unittest.main()
