"""Test the Alerts page: row states, details, the one switch, the navigation mark and the page controls."""
from __future__ import annotations

import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.alerts import active, registry
from scripts.console_text.test_support import accepting_console_text
from scripts.lint.memory_test_support import copy_config_file_fixture, write_config_fixture
from scripts.review_links import alerts_page, console_tune
from scripts.review_links.browser_test_support import firefox_probe_results

REPOSITORY = Path(__file__).resolve().parents[2]
SPEND = active.ActiveAlert("AWS spend reached the daily limit: $21 of $20.", 1_000.0, "New AWS work drains to natedev.",
                           "AWS daily limit reached.", "builds", "The day ends.", until=10_000.0)
DEGRADED = tuple(alert.number for alert in registry.alerts() if isinstance(alert.sender, registry.Missing))


class AlertsPageTests(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.enterContext(accepting_console_text())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="alerts-page-test-")))
        config = self.root / "config"
        config.mkdir()
        for name in ("console", "change_review", "review_links"):
            _ = write_config_fixture(config / f"{name}.conf")
        files = {part.file for alert in registry.alerts() for part in (*alert.threshold, *alert.repeats)
                 if isinstance(part, registry.Setting)} | {alerts_page.SWITCH_FILE}
        for name in files:
            _ = copy_config_file_fixture(REPOSITORY / "config" / f"{name}.conf", config / f"{name}.conf")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "CONF_DIR": str(config), "XDG_STATE_HOME": str(self.root / "state"), "USER_ZONE": "America/New_York",
            "REVIEW_LINKS_ROOT": str(self.root / "reviews")})))

    def row(self, body: str, number: int) -> str:
        found = re.search(rf'<tr id="alert-{number}"[^>]*>.*?</tr>', body)
        assert found is not None, number
        return found.group(0)

    def test_rows_show_active_degraded_and_working_states(self) -> None:
        active.record(21, SPEND)
        body = alerts_page.render(5_000.0).decode()
        self.assertIn('data-state="red"', self.row(body, 21))
        self.assertIn("AWS spend reached the daily limit: $21 of $20.", body)
        for number in DEGRADED:
            with self.subTest(number=number):
                self.assertIn('data-state="yellow"', self.row(body, number))
                self.assertIn(f'data-open="{number}"', self.row(body, number))
                self.assertIn('>Locked</td>', self.row(body, number))
        self.assertEqual(body.count("Locked until a sender exists."), len(DEGRADED))
        self.assertIn('data-state="green"', self.row(body, 22))
        self.assertNotIn("data-open=", self.row(body, 22))
        self.assertNotIn('data-detail="22"', body)
        self.assertRegex(body, r'<details class="alerts-group" id="alerts-aws" data-section open>')
        self.assertRegex(body, r'<details class="alerts-group" id="alerts-disk" data-section>')
        self.assertEqual(body.count('class="chip"'), 3)
        self.assertEqual(body.count("<table class=\"alerts\">"), len(registry.SECTIONS))

    def test_an_ended_record_shows_the_row_as_working(self) -> None:
        active.record(21, SPEND)
        body = alerts_page.render(10_000.0).decode()
        self.assertIn('data-state="green"', self.row(body, 21))

    def test_only_the_first_row_has_a_switch_and_it_shows_the_live_setting(self) -> None:
        body = alerts_page.render().decode()
        live = "true" if alerts_page.switch_on() else "false"
        self.assertEqual(body.count('class="alert-switch" role="switch"'), 1)
        self.assertIn(f'aria-checked="{live}"', self.row(body, alerts_page.SWITCHED_ALERT))
        self.assertIn(">On</td>", self.row(body, 2))

    def test_the_switch_saves_only_on_or_off(self) -> None:
        self.assertIsInstance(alerts_page.save_switch("maybe"), console_tune.Refused)
        with patch.object(console_tune, "publish_setting", return_value=console_tune.Saved()) as publish:
            self.assertIsInstance(alerts_page.save_switch("off"), console_tune.Saved)
        self.assertEqual(publish.call_args.args, (alerts_page.SWITCH_FILE, alerts_page.SWITCH_KEY, "off"))

    def test_the_navigation_mark_names_the_worst_state(self) -> None:
        self.assertEqual(alerts_page.nav_alert(5_000.0), {"level": "warning", "name": f"{len(DEGRADED)} alerts degraded"})
        active.record(21, SPEND)
        self.assertEqual(alerts_page.nav_alert(5_000.0), {"level": "urgent", "name": "1 alert active"})

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_filter_sort_fold_and_refresh_keep_what_the_user_chose(self) -> None:
        active.record(21, SPEND)
        page = alerts_page.render(5_000.0).decode()
        probe = """<script>
(async()=>{
 const failures=[],check=(ok,label)=>{if(!ok) failures.push(label);};
 const q=selector=>document.querySelector(selector),all=selector=>[...document.querySelectorAll(selector)];
 const shownRows=()=>all('tr[data-state]').filter(row=>!row.hidden);
 const refresh=()=>new Promise((resolve,reject)=>{
  const view=q('[data-alerts]');
  const observer=new MutationObserver(()=>{if(view.isConnected) return;observer.disconnect();clearTimeout(deadline);resolve();});
  const deadline=setTimeout(()=>{observer.disconnect();reject(new Error('The page did not refresh.'));},4000);
  observer.observe(view.parentElement,{childList:true});
  dispatchEvent(new MessageEvent('message',{source:parent,origin:location.origin,data:'console-shown'}));
 });
 try{
  check(q('#alerts-aws').open && !q('#alerts-disk').open,'open only the section with an active alert');
  q('[data-filter="yellow"]').click();
  check(shownRows().length===DEGRADED && shownRows().every(row=>row.dataset.state==='yellow'),'show only the degraded rows');
  check(all('[data-section]').filter(section=>!section.hidden).every(section=>section.open),'open each section with a shown row');
  check(q('#alerts-builds').hidden,'hide a section with no shown row');
  q('[data-filter="yellow"]').click();
  check(shownRows().length===all('tr[data-state]').length && !q('#alerts-disk').open && q('#alerts-aws').open,
   'restore the rows and the open sections');
  q('#alerts-aws th[data-sort="name"] .sort').click();
  const names=all('#alerts-aws tr[data-state]').map(row=>row.dataset.sortName);
  check(JSON.stringify(names)===JSON.stringify([...names].sort((a,b)=>a.localeCompare(b))),'sort by name');
  check(all('th[data-sort="name"]').every(head=>head.getAttribute('aria-sort')==='ascending'),'mark the sorted head');
  q('#alerts-aws th[data-sort="name"] .sort').click();
  check(q('#alerts-aws th[data-sort="name"]').getAttribute('aria-sort')==='descending','reverse the sort');
  q('[data-open="21"]').click();
  const detail=q('[data-detail="21"]');
  check(!detail.hidden && detail.previousElementSibling.id==='alert-21','open the detail under its row');
  q('[data-filter="red"]').click();
  await refresh();
  check(q('[data-filter="red"]').getAttribute('aria-pressed')==='true' && shownRows().length===1,'keep the filter after a refresh');
  check(!q('[data-detail="21"]').hidden,'keep the open detail after a refresh');
  check(q('#alerts-aws th[data-sort="name"]').getAttribute('aria-sort')==='descending','keep the sort after a refresh');
  q('[data-filter="red"]').click();
  q('[data-fold]').click();
  check(all('[data-section]').every(section=>section.open) && q('[data-fold]').dataset.fold==='collapse','expand all');
  q('[data-fold]').click();
  check(all('[data-section]').every(section=>!section.open),'collapse all');
  q('[data-section-link][href="#alerts-disk"]').click();
  check(q('#alerts-disk').open,'a section link opens its section');
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();</script>""".replace("DEGRADED", str(len(DEGRADED)))
        self.assertEqual(firefox_probe_results(page.replace("</body>", probe + "</body>").encode()), [[]])


if __name__ == "__main__":
    _ = unittest.main()
