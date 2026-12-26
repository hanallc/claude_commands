"""Check how the console reads its Undo time, its theme and the Studio closed-items switch."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from urllib.parse import parse_qs
from unittest import TestCase
from unittest.mock import Mock, patch

from scripts.agents import remote
from scripts.lib import atomic_file, conf, user_zone, zone
from scripts.lint.memory_test_support import write_config_fixture
from scripts.review_links import console_theme, console_tune, save_outbox, save_receipts, send_hold, settings_page
from scripts.review_links.browser_test_support import UNTIL_SCRIPT, firefox_probe_results
from scripts.review_links.setting_controls_test_support import assert_shared_switches
from scripts.whoami import github_unlock

UNLOCK_DAYS = 12

UNLOCK_REFRESH_PROBE = b"""<script>
(async()=>{""" + UNTIL_SCRIPT.encode() + br"""
 const failures=[],fetchResults=window.fetch;
 try{
  const card=document.getElementById('github-unlock');
  const oldRows=card.querySelector('.unlock-machines');
  const go=document.getElementById('github-unlock-go');
  const originalDate=oldRows.querySelector('time').dateTime;
  let requested;
  window.fetch=async(url,options)=>{
   if(url===location.href){
    requested=options.cache;
    return {ok:true,text:async()=>'<section id="github-unlock"><ul class="unlock-machines">'
     +'<li><time datetime="2026-12-06">Dec 6</time></li></ul></section>'+studioDetailEnd};
   }
   if(options?.method==='POST'){
    const choice=new URLSearchParams(options.body).get('value');
    return Response.json({state:'saved',live_value:choice});
   }
   return {ok:true,json:async()=>({token:'fixture-token'})};
  };
  const input=card.querySelector('input[type=range]'), caption=card.querySelector('.setting-slider-now');
  const tick=card.querySelector('.setting-slider-tick');
  for(const [value,hidden] of [['12',true],['5',false],['12',true],['5',false]]){
   input.value=value;
   input.dispatchEvent(new Event('input',{bubbles:true}));
   if(caption.hidden!==hidden || !input.getAttribute('aria-describedby').split(' ').includes(caption.id)){
    failures.push('Show the saved value when it differs from the choice.');
   }
   if([tick,caption].some(mark=>(mark.getClientRects().length===0)!==hidden)){
    failures.push('Hide the tick and caption when the values match.');
   }
  }
  go.querySelector('[data-setting-go]').click();
  const saved=new Promise(resolve=>go.addEventListener('setting-saved',resolve,{once:true}));
  go.querySelector('[data-setting-save]').click();
  await saved;
  if(!tick.hidden || !caption.hidden || caption.textContent!=='Now 5'){
   failures.push('Hide the tick and caption after Go saves the value.');
  }
  await until(()=>!oldRows.isConnected,'The unlock dates did not refresh.');
  const date=card.querySelector('.unlock-machines time').dateTime;
  if(requested!=='no-store' || date===originalDate || date!=='2026-12-06'){
   failures.push('Settings did not show the new date after Go saved the setting.');
  }
 }catch(error){failures.push(String(error));}
 await fetchResults('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""


class UndoTimeTests(TestCase):
    def test_undo_time_uses_the_saved_choice_or_the_config_default(self) -> None:
        config = conf.read(Path(__file__).resolve().parents[2] / "config/review_links.conf")
        with TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertEqual(settings_page.undo_seconds(root, config), 10)
            path = root / settings_page.SETTINGS_FILE
            _ = path.write_text('{"seconds":7}', encoding="utf-8")
            self.assertEqual(settings_page.undo_seconds(root, config), 7)

    def test_recovery_syncs_the_visible_undo_time(self) -> None:
        config = conf.read(Path(__file__).resolve().parents[2] / "config/review_links.conf")
        with TemporaryDirectory() as folder, patch.dict(os.environ, REVIEW_LINKS_ROOT=folder):
            root = Path(folder)
            request = send_hold.new_hold_id()

            def receipt() -> save_receipts.Receipt:
                return save_receipts.check(settings_page.PAGE_PATH, {}, b"seconds=7", request)

            with patch.object(atomic_file, "sync_folder", side_effect=OSError("Interrupted sync")):
                with self.assertRaises(settings_page.SaveSyncUnconfirmed) as failed:
                    _ = settings_page.save(root, config, "7")
                with self.assertRaises(settings_page.SettingsSyncUnconfirmed):
                    _ = receipt()
            result = receipt()
            assert isinstance(result, save_receipts.Done)
            self.assertEqual(result.response["hold"], failed.exception.visible["hold"])
            self.assertEqual(result.response["seconds"], 7)

    def test_invalid_saved_undo_time_uses_the_config_default(self) -> None:
        config = conf.read(Path(__file__).resolve().parents[2] / "config/review_links.conf")
        with TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / settings_page.SETTINGS_FILE
            for contents in ("{", "[]", '{"seconds":true}', '{"seconds":11}', '{"seconds":"7"}'):
                with self.subTest(contents=contents):
                    _ = path.write_text(contents, encoding="utf-8")
                    self.assertEqual(settings_page.undo_seconds(root, config), 10)


class StudioClosedSwitchTests(TestCase):
    def test_the_help_only_describes_links_to_closed_items(self) -> None:
        config = conf.read(Path(__file__).resolve().parents[2] / "config/review_links.conf")
        with TemporaryDirectory() as folder, patch.object(settings_page, "unlock_card", return_value=""):
            page = settings_page.render(Path(folder), config, "token")
        self.assertNotIn(b"When off, the Studio hides closed items.", page)
        self.assertIn(b'aria-describedby="studio-closed-help"', page)
        self.assertIn(b'<span id="studio-closed-help">A link to a closed item in an open item still opens it.</span>',
                      page)

    def test_the_switch_is_off_until_saved_and_a_damaged_file_reads_off(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertFalse(settings_page.studio_shows_closed(root))
            with self.assertRaises(ValueError):
                _ = settings_page.save_studio_closed(root, "yes")
            self.assertFalse((root / settings_page.STUDIO_CLOSED_FILE).exists())
            self.assertTrue(settings_page.save_studio_closed(root, "on"))
            self.assertTrue(settings_page.studio_shows_closed(root))
            self.assertFalse(settings_page.save_studio_closed(root, "off"))
            self.assertFalse(settings_page.studio_shows_closed(root))
            for contents in ("{", "[]", '{"show_closed":1}', '{"show_closed":"true"}'):
                with self.subTest(contents=contents):
                    _ = (root / settings_page.STUDIO_CLOSED_FILE).write_text(contents, encoding="utf-8")
                    self.assertFalse(settings_page.studio_shows_closed(root))


class ThemeTests(TestCase):
    def test_a_saved_theme_marks_each_document_and_no_save_follows_the_system(self) -> None:
        page = b'<!doctype html><html lang="en"><head></head><body></body></html>'
        with TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertEqual(settings_page.theme(root), settings_page.SystemTheme())
            self.assertIs(settings_page.with_theme(page, settings_page.theme(root)), page)
            for choice in settings_page.Theme:
                with self.subTest(choice=choice):
                    self.assertEqual(settings_page.save_theme(root, choice.value), choice)
                    self.assertEqual(settings_page.theme(root), choice)
                    self.assertEqual(settings_page.with_theme(page, choice),
                                     page.replace(b"<html", f'<html data-theme="{choice.value}"'.encode()))

    def test_an_unknown_or_damaged_theme_saves_nothing_and_follows_the_system(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            with self.assertRaises(ValueError):
                _ = settings_page.save_theme(root, "blue")
            self.assertFalse((root / settings_page.THEME_FILE).exists())
            for contents in ("{", "[]", '{"theme":"blue"}', '{"theme":1}'):
                with self.subTest(contents=contents):
                    _ = (root / settings_page.THEME_FILE).write_text(contents, encoding="utf-8")
                    self.assertEqual(settings_page.theme(root), settings_page.SystemTheme())

    def test_the_tokens_hold_a_high_contrast_palette_for_each_theme_name(self) -> None:
        palette = console_theme.palette("--a:1", "--a:2", "--a:3", scheme=True, scope=" .x")
        self.assertEqual(palette.splitlines(), [
            ":root .x{color-scheme:light;--a:1}",
            '@media (prefers-color-scheme:dark){:root:not([data-theme="light"]) .x{color-scheme:dark;--a:2}}',
            ':root[data-theme="dark"] .x{color-scheme:dark;--a:2}',
            ':root[data-theme="contrast"] .x{color-scheme:dark;--a:3}'])
        self.assertIn(':root[data-theme="contrast"]{color-scheme:dark;--bg:#000000;', console_theme.TOKENS)
        self.assertIn(':root[data-theme="contrast"] a{color:var(--accent);text-decoration:underline}', console_theme.TOKENS)


class TimeZoneUndoTests(TestCase):
    def test_a_new_process_reads_the_receipt_and_enforces_its_deadline(self) -> None:
        before, chosen = "America/New_York", "America/Los_Angeles"
        saved_at = 10_000_000_000
        seconds = 10
        expires = saved_at + int((seconds + send_hold.RELEASE_GRACE_SECONDS) * 1_000_000_000)
        command = """
import sys
import time
from pathlib import Path
from unittest.mock import ANY, patch
from scripts.lib import zone
from scripts.review_links import send_hold, settings_page

folder, hold, now, before, chosen = sys.argv[1:]
with patch.object(zone, 'change_zone') as change, patch.object(time, 'time_ns', return_value=int(now)):
    result = settings_page.undo_zone(Path(folder), hold)
    if result is send_hold.UndoResult.UNDONE:
        change.assert_called_once_with(before, report=ANY, expected=chosen, defer=None)
    else:
        change.assert_not_called()
    print(result.value)
"""
        for now, expected in ((expires - 1, send_hold.UndoResult.UNDONE),
                              (expires, send_hold.UndoResult.ALREADY_SENT)):
            with self.subTest(now=now), TemporaryDirectory() as folder:
                root = Path(folder)
                with (patch.object(user_zone, "configured_zone_name", return_value=before),
                      patch.object(zone, "change_zone", return_value=zone.ZoneChange(chosen, before, True)),
                      patch.object(time, "time_ns", return_value=saved_at)):
                    saved = settings_page.save_zone(root, chosen, seconds)
                self.assertTrue(saved["hold"])
                result = subprocess.run([sys.executable, "-c", command, folder, saved["hold"], str(now), before, chosen],
                                        cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), expected.value)


    def test_zone_retry_keeps_the_original_undo_after_the_zone_write(self) -> None:
        before, chosen = "America/New_York", "Asia/Tokyo"
        with TemporaryDirectory() as folder, patch.dict(os.environ, CONF_DIR=folder):
            root = Path(folder)
            path = root / "user_zone.conf"
            _ = path.write_text(f"zone={before}\n")

            def interrupt(name: str, **options: object) -> zone.ZoneChange:
                self.assertEqual(options["expected"], user_zone.configured_zone_name())
                _ = path.write_text(f"zone={name}\n")
                raise InterruptedError("Stopped after the zone write.")

            with patch.object(zone, "change_zone", interrupt), self.assertRaises(InterruptedError):
                _ = settings_page.save_zone(root, chosen, 30)
            first = settings_page.ZONE_UNDO.read(root)
            assert isinstance(first, settings_page.UndoReceipt)
            with patch.object(zone, "change_zone", return_value=zone.ZoneChange(chosen, chosen, True)):
                again = settings_page.save_zone(root, chosen, 30)
            self.assertEqual((again["hold"], again["previous"]), (first.undo_id, before))

            def restore(name: str, **options: object) -> zone.ZoneChange:
                previous = user_zone.configured_zone_name()
                self.assertEqual(options["expected"], previous)
                _ = path.write_text(f"zone={name}\n")
                return zone.ZoneChange(name, previous, True)

            with patch.object(zone, "change_zone", restore):
                self.assertIs(settings_page.undo_zone(root, again["hold"]), send_hold.UndoResult.UNDONE)
            self.assertEqual(user_zone.configured_zone_name(), before)

    def test_a_refused_zone_change_keeps_the_earlier_undo(self) -> None:
        before, chosen, refused = "America/New_York", "Asia/Tokyo", "Asia/Ho_Chi_Minh"
        with TemporaryDirectory() as folder, patch.dict(os.environ, CONF_DIR=folder):
            root = Path(folder)
            path = root / "user_zone.conf"
            _ = path.write_text(f"zone={before}\n")

            def change(name: str, **_options: object) -> zone.ZoneChange:
                previous = user_zone.configured_zone_name()
                _ = path.write_text(f"zone={name}\n")
                return zone.ZoneChange(name, previous, True)

            with patch.object(zone, "change_zone", side_effect=zone.Refusal("The zone did not change.")):
                with self.assertRaises(zone.Refusal):
                    _ = settings_page.save_zone(root, refused, 30)
                self.assertIsNone(settings_page.ZONE_UNDO.read(root))
            with patch.object(zone, "change_zone", change):
                saved = settings_page.save_zone(root, chosen, 30)
            with patch.object(zone, "change_zone", side_effect=OSError("The disk is full.")), self.assertRaises(OSError):
                _ = settings_page.save_zone(root, refused, 30)
            with patch.object(zone, "change_zone", change):
                self.assertIs(settings_page.undo_zone(root, saved["hold"]), send_hold.UndoResult.UNDONE)
            self.assertEqual(user_zone.configured_zone_name(), before)


class TimeZoneMenuTests(TestCase):
    def check_menu(self, probe: bytes, *, current: str = "America/New_York") -> None:
        config = conf.read(Path(__file__).resolve().parents[2] / "config/review_links.conf")
        instant = datetime(2026, 12, 7, 22, 46, tzinfo=timezone.utc)
        with (TemporaryDirectory() as folder, patch.dict(os.environ, {"USER_ZONE": current}),
              patch("scripts.review_links.settings_zone.datetime", new=Mock(now=Mock(return_value=instant))),
              patch.object(settings_page, "unlock_card", return_value="")):
            page = settings_page.render(Path(folder), config, "fixture-token")
        self.assertEqual(firefox_probe_results(page.replace(b"</body>", probe + b"</body>")), [[]])

    def test_the_menu_shows_utc_and_one_city_per_old_name(self) -> None:
        self.check_menu(br"""<script>
(async()=>{
 const failures=[];
 const picker=document.getElementById('time-zone-picker'), clock=picker.querySelector('time');
 const dubai=/^\d{2}:\d{2} UTC\+04:00$/;
 if(!dubai.test(clock.textContent)) failures.push('The first clock has the wrong format.');
 picker.click();
 if(!dubai.test(clock.textContent)) failures.push('The refreshed clock has the wrong format.');
 const rows=Array.from(document.querySelectorAll('#time-zone-cities button'));
 const shown=rows.map(row=>row.dataset.city);
 for(const name of ['UTC','Kyiv','Kolkata','Buenos Aires','Louisville']){
  if(shown.filter(city=>city===name).length!==1) failures.push('Expected one row for '+name+'.');
 }
 if(shown.includes('Kiev') || shown.includes('Calcutta')) failures.push('The menu has an old city name.');
 const utc=rows.find(row=>row.dataset.zone==='UTC');
 const utcTime=utc?.querySelector('time').textContent;
 if(!/^\d{2}:\d{2} UTC$/.test(utcTime)){
  failures.push('The UTC clock has the wrong format: '+utcTime);
 }
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>""", current="Asia/Dubai")

    def test_the_row_and_menu_refresh_the_time_with_the_server_labels(self) -> None:
        self.check_menu(b"""<script>
(async()=>{
 const failures=[];
 const picker=document.getElementById('time-zone-picker');
 const clocks=[picker,...['America/New_York','America/Los_Angeles'].map(zone=>
  document.querySelector('#time-zone-cities button[data-zone="'+zone+'"]'))];
 function check(expected){
  for(const [index,button] of clocks.entries()){
   const actual=button.querySelector('time').textContent;
   if(actual!==expected[index]) failures.push('Expected '+expected[index]+', got '+actual+'.');
  }
 }
 check(['02:46 UTC+04:00','17:46 EST','14:46 PST']);
 const RealDate=window.Date;
 window.Date=class extends RealDate{
  constructor(...values){super(...(values.length ? values : ['2026-12-07T22:49:00Z']));}
 };
 picker.click();
 window.Date=RealDate;
 check(['02:49 UTC+04:00','17:49 EST','14:49 PST']);
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>""", current="Asia/Dubai")

    def test_the_theme_changes_at_the_press_and_a_refused_save_puts_it_back(self) -> None:
        self.check_menu(br"""<script>
(async()=>{""" + UNTIL_SCRIPT.encode() + br"""
 const failures=[];
 try{
  const realFetch=window.fetch;
  let answer;
  window.fetch=(url,options)=>{
   if(!url.endsWith('/console/settings.html')) return realFetch(url,options);
   return new Promise(resolve=>{answer=resolve;});
  };
  const refuse=()=>answer(Response.json({reason:'Refused by the fixture.'},{status:400}));
  const pressed=()=>document.querySelector('#theme button[aria-pressed=true]').value;
  const before=pressed(), wanted=before==='dark' ? 'light' : 'dark';
  document.querySelector('#theme button[value='+wanted+']').click();
  if(pressed()!==wanted || document.documentElement.dataset.theme!==wanted){
   failures.push('The theme did not change at the press.');
  }
  refuse();
  await until(()=>pressed()===before && document.getElementById('theme-error').textContent,
   'The refused theme did not return to the saved theme.');
  if(pressed()!==before) failures.push('A refused theme save did not put the theme back.');
  if(document.getElementById('theme-error').textContent!=='Refused by the fixture.'){
   failures.push('A refused theme save did not show itself.');
  }
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>""")

    def test_reload_saves_the_last_theme_before_the_first_reply(self) -> None:
        config = conf.read(Path(__file__).resolve().parents[2] / "config/review_links.conf")
        with (TemporaryDirectory() as folder, patch.object(settings_page, "unlock_card", return_value=""),
              patch.dict(os.environ, USER_ZONE="UTC")):
            root = Path(folder)
            page = settings_page.render(root, config, "fixture-token")
            choices: list[str] = []

            def save(body: bytes) -> tuple[int, bytes]:
                choice = settings_page.save_theme(root, parse_qs(body.decode())["theme"][0])
                choices.append(choice.value)
                return 200, json.dumps({"theme": choice.value}).encode()

            probe = br"""<script>
(async()=>{""" + UNTIL_SCRIPT.encode() + br"""
 const send=fetch,failures=[];
 try{
  if(!sessionStorage.reloading){
   window.fetch=()=>new Promise(()=>{});
   document.querySelector('#theme button[value=dark]').click();
   document.querySelector('#theme button[value=light]').click();
   sessionStorage.reloading='1';
   location.reload();
   return;
  }
  const keys=()=>Object.keys(localStorage).filter(key=>key.startsWith('console-save:'));
  if(keys().length!==2) throw Error('The reload lost a choice.');
  top.fetch=(url,options)=>url.endsWith('/confirm') ? Promise.resolve(top.Response.json({}))
   :send('/accounts',options);
  const script=top.document.createElement('script');
  script.textContent=""" + json.dumps(save_outbox.SCRIPT).encode() + br""";
  top.document.head.append(script);
  await until(()=>!keys().length,'The console did not finish both saves.');
 }catch(error){failures.push(String(error));}
 await send('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
            self.assertEqual(firefox_probe_results(page.replace(b"</body>", probe + b"</body>"), post_page=save), [[]])
            self.assertEqual(choices, ["dark", "light"])
            self.assertEqual(settings_page.theme(root), settings_page.Theme.LIGHT)

    def test_outage_before_the_reply_keeps_undo_for_the_time_and_zone(self) -> None:
        self.check_menu(br"""<script>
(async()=>{""" + UNTIL_SCRIPT.encode() + br"""
 const send=fetch,failures=[],attempts=new Map();
 window.fetch=async(url,options)=>{
  if(url.endsWith('/confirm')) return new Promise(()=>{});
  if(!url.endsWith('/console/settings.html')) return send(url,options);
  const fields=new URLSearchParams(options.body);
  const key=fields.has('seconds') ? 'time' : 'zone';
  if(!attempts.has(key)){
   attempts.set(key,performance.now());
   return Response.json({code:'console_down'},{status:503});
  }
  const value=key==='time' ? {seconds:6,previous:10} :
   {zone:fields.get('zone'),label:'UTC',previous:'America/New_York',previous_label:'EST'};
  return Response.json({...value,hold:(key==='time'?'a':'b').repeat(24),remaining_seconds:0.75,processing_seconds:0});
 };
 try{
  const input=document.querySelector('#undo-time input[type=range]');
  input.value='6';
  input.dispatchEvent(new Event('change',{bubbles:true}));
  const undo=()=>top.document.querySelector('[data-send-undo] button');
  await until(()=>undo(),'The slider lost Undo during the outage.');
  const previous=undo();
  document.getElementById('time-zone-picker').click();
  document.querySelector('#time-zone-cities [data-zone="UTC"]').click();
  await until(()=>undo() && undo()!==previous,'The city lost Undo during the outage.');
 }catch(error){failures.push(String(error));}
 await send('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>""")

    def test_city_matches_rank_by_prefix_and_span(self) -> None:
        self.check_menu(b"""<script>
(async()=>{
 const failures=[];
 try{
  document.getElementById('time-zone-picker').click();
  const search=document.getElementById('time-zone-search');
  function results(query){
   search.value=query;
   search.dispatchEvent(new Event('input'));
   const rows=Array.from(document.querySelectorAll('#time-zone-cities button:not([hidden])'));
   if(search.getAttribute('aria-activedescendant')!==rows[0]?.id){
    failures.push('The first match is not active for '+query+'.');
   }
   return rows.map(row=>row.dataset.zone);
  }
  function before(zones,first,second){
   if(!zones.includes(first) || zones.indexOf(first)>=zones.indexOf(second)){
    failures.push(first+' did not rank before '+second+'.');
   }
  }
  const lo=results('lo');
  before(lo,'Europe/London','America/Los_Angeles');
  before(lo,'America/Los_Angeles','America/Blanc-Sablon');
  before(results('yo'),'America/New_York','Asia/Tokyo');
  before(results('slo'),'Europe/Oslo','America/Blanc-Sablon');
  if(results('ny')[0]!=='America/New_York') failures.push('New York did not rank first for ny.');
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>""")

    def test_undo_does_not_replace_a_queued_slider_change(self) -> None:
        self.check_menu(br"""<script>
(async()=>{""" + UNTIL_SCRIPT.encode() + br"""
 const failures=[],input=document.querySelector('#undo-time input[type=range]');
 const realFetch=window.fetch,posts=[];
 let release;
 window.fetch=async(url,options)=>{
  if(String(url).endsWith('/undo')) return {ok:true,json:async()=>({outcome:'undone'})};
  if(!String(url).endsWith('/console/settings.html')) return realFetch(url,options);
  const seconds=Number(new URLSearchParams(options.body).get('seconds'));
  posts.push(seconds);
  if(posts.length===2) await new Promise(resolve=>{release=resolve;});
  return Response.json({seconds,previous:10,hold:'9'.repeat(24),remaining_seconds:8,processing_seconds:0});
 };
 const move=value=>{
  input.value=value;
  input.dispatchEvent(new Event('input',{bubbles:true}));
  input.dispatchEvent(new Event('change',{bubbles:true}));
 };
 try{
  const toast=()=>window.top.document.querySelector('[data-send-undo]');
  move(4);
  await until(()=>toast()?.querySelector('button'),'The first save did not show Undo.');
  const saved=toast();
  const undo=saved.querySelector('button');
  move(6);
  move(8);
  undo.click();
  if(input.value!=='8') failures.push('Undo replaced the queued time.');
  await until(()=>!saved.isConnected,'The Undo toast did not close.');
  release();
  await until(()=>posts.length>=3 && !input.form.dataset.saving,'The queued save did not finish.');
  if(posts.join()!=='4,6,8' || input.value!=='8') failures.push('The last save lost the queued time.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>""")

    def test_ordered_city_letters_filter_the_menu_and_enter_chooses_the_first_match(self) -> None:
        self.check_menu(br"""<script>
(async()=>{""" + UNTIL_SCRIPT.encode() + br"""
 const failures=[], picker=document.getElementById('time-zone-picker');
 try{
  let selected=picker.dataset.zone, release, refusal='';
  const realFetch=window.fetch;
  const undo=()=>window.top.document.querySelector('[data-send-undo] button[aria-label="Undo time zone change"]');
  const error=document.getElementById('time-zone-error');
  const refused=reason=>!error.hidden && error.textContent.includes(reason) && picker.dataset.zone==='America/New_York';
  const finishSave=async()=>{
   const previous=undo();
   release();
   await until(()=>undo() && undo()!==previous,'The save did not show a new Undo button.');
  };
  const hold='9'.repeat(24);
  const label=zone=>zone==='America/Los_Angeles' ? 'PST' : 'EST';
  window.fetch=async(url,options)=>{
   if(url==='/send-hold/'+hold+'/undo') return new Promise(resolve=>{release=resolve;});
   if(!url.endsWith('/console/settings.html')) return realFetch(url,options);
   if(refusal) return Response.json({reason:refusal},{status:400});
   const previous=selected;
   await new Promise(resolve=>{release=resolve;});
   selected=new URLSearchParams(options.body).get('zone');
   return Response.json({zone:selected,label:label(selected),previous,previous_label:label(previous),
    hold,remaining_seconds:5,processing_seconds:0});
  };
  picker.click();
  const search=document.getElementById('time-zone-search');
  const visible=()=>Array.from(document.querySelectorAll('#time-zone-cities button:not([hidden])'));
  const filter=value=>{search.value=value; search.dispatchEvent(new Event('input'));};
  if(document.activeElement!==search) failures.push('The search did not receive focus.');
  filter('Ls ngls');
  const first=visible()[0];
  if(first?.dataset.zone!=='America/Los_Angeles') failures.push('The ordered letters did not match Los Angeles.');
  if(!/^\d{2}:\d{2}\s+\S+/.test(first?.querySelector('time').textContent)) failures.push('The result has no local time.');
  filter('zzzzzz');
  if(visible().length || document.getElementById('time-zone-empty').hidden) failures.push('The list did not clear.');
  filter('Ls ngls');
  search.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true}));
  if(picker.dataset.zone!=='America/Los_Angeles') failures.push('Enter waited for the save.');
  await finishSave();
  if(selected!=='America/Los_Angeles' || picker.dataset.zone!==selected) failures.push('Enter did not choose the first city.');
  if(picker.querySelector('time span:last-child').textContent!=='PST') failures.push('The row did not show PST.');
  picker.click();
  filter('nw yrk');
  visible()[0]?.click();
  if(picker.dataset.zone!=='America/New_York') failures.push('The city waited for the save.');
  await finishSave();
  if(selected!=='America/New_York' || picker.dataset.zone!==selected) failures.push('The city button did not choose its zone.');
  if(picker.querySelector('time span:last-child').textContent!=='EST') failures.push('The row did not show EST.');
  undo().click();
  if(undo() || picker.dataset.zone!=='America/Los_Angeles') failures.push('Undo waited for the reply.');
  release(Response.json({reason:'Undo refused.'},{status:409}));
  await until(()=>refused('Undo refused.'),'The page did not show the Undo refusal.');
  if(picker.dataset.zone!=='America/New_York' || error.hidden || !error.textContent.includes('Undo refused.'))
   failures.push('A failed Undo did not restore the city and show the reason.');
  refusal='City refused.';
  picker.click();filter('Ls ngls');visible()[0].click();
  await until(()=>refused('City refused.'),'The page did not show the city refusal.');
  if(picker.dataset.zone!=='America/New_York' || error.hidden || !error.textContent.includes('City refused.'))
   failures.push('A failed save did not restore the city and show the reason.');
  refusal='';
  picker.click();filter('Ls ngls');visible()[0].click();
  await finishSave();
  picker.click();filter('nw yrk');visible()[0].click();
  await finishSave();
  const pendingUndo=undo().closest('[data-send-undo]');
  undo().click();
  const finishUndo=release;
  refusal='Tokyo refused.';
  picker.click();filter('Tokyo');visible()[0].click();
  finishUndo(Response.json({reason:'Undo refused.'},{status:409}));
  await until(()=>!pendingUndo.isConnected && refused('Tokyo refused.'),'The two refusals did not finish.');
  if(picker.dataset.zone!=='America/New_York') failures.push('Two refusals must keep the saved city.');
  refusal='';
  picker.click();filter('Ls ngls');visible()[0].click();
  await finishSave();
  picker.click();filter('nw yrk');visible()[0].click();
  await finishSave();
  undo().click();
  release(Response.json({outcome:'undone'}));
  await until(()=>window.top.document.querySelector('[data-send-undo] span')?.textContent==='Restored. The Mac gets it when it is on.',
   'The page did not confirm Undo.');
  if(picker.dataset.zone!=='America/Los_Angeles' || picker.querySelector('time span:last-child').textContent!=='PST'){
   failures.push('Undo did not restore Los Angeles and PST.');
  }
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>""")


class GitHubUnlockCardTests(TestCase):
    def test_the_card_shows_the_days_slider_and_each_machine(self) -> None:
        home = Path(self.enterContext(TemporaryDirectory()))
        config = home / "config/accounts.conf"
        _ = write_config_fixture(config, f"github_unlock_days={UNLOCK_DAYS}\ngithub_unlock_remote_read_minutes=5\n"
                                 + "github_unlock_notice_days=7\n")
        _ = write_config_fixture(config.with_name("machines.conf"),
            "aliases=natedev mac\nnatedev.platform=linux\nnatedev.hosts=natedev\n"
            + "mac.platform=darwin\nmac.hosts=mac-host\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "HOME": str(home), "CONF_DIR": str(config.parent), "USER_ZONE": "America/New_York"})))
        _ = self.enterContext(patch.object(remote, "local_machine", return_value="natedev"))
        _ = self.enterContext(patch.object(remote, "other_machine", return_value="mac"))
        now = datetime.now(timezone.utc)
        state = home / ".local/state/github-unlock"
        state.mkdir(parents=True)
        for machine, cached in (("natedev", github_unlock.SshCache.WARM), ("mac", github_unlock.SshCache.COLD)):
            _ = (state / f"{machine}.json").write_text(github_unlock.UnlockObservation(
                now - timedelta(hours=1), None, cached, now).json_line(), encoding="utf-8")
        review_config = config.with_name("review_links.conf")
        _ = write_config_fixture(review_config)
        page = settings_page.render(home / "reviews", conf.read(review_config), "fixture-token")
        assert_shared_switches(self, page)
        card = page.decode()
        self.assertIn('min="1" max="90" step="1" value="12"', card)
        self.assertIn('class="setting-slider-tick" aria-hidden="true" hidden>', card)
        self.assertIn('id="github-unlock-days-now" hidden>Now 12</span>', card)
        self.assertIn('data-page="settings" data-key="github_unlock_days"', card)
        self.assertIn(f"({UNLOCK_DAYS} days left)", card)
        self.assertIn("<b>mac</b><span>locked: run <code>github-warmup</code> in a terminal on mac</span>", card)

        self.assertIn("The Accounts page warns 7 days before a lock,", card)
        _ = write_config_fixture(config, "github_unlock_notice_days=1\n")
        _ = (state / "mac.json").write_text(github_unlock.UnlockObservation(
            github_unlock.UnavailableUnlockTime.MISSING, None, github_unlock.SshCache.WARM, now)
            .json_line(), encoding="utf-8")
        with_missing_time = settings_page.unlock_card()
        self.assertIn("<b>natedev</b><span>unlocked until <time", with_missing_time)
        self.assertIn("<b>mac</b><span>unknown</span>", with_missing_time)
        self.assertIn("The Accounts page warns 1 day before a lock,", with_missing_time)

        _ = write_config_fixture(config, "github_unlock_notice_days=invalid\n")
        error = settings_page.unlock_card()
        self.assertIn('class="action-failure" role="alert"', error)
        self.assertIn("github_unlock_notice_days", error)
        self.assertEqual(firefox_probe_results(page.replace(b"</body>", UNLOCK_REFRESH_PROBE + b"</body>")), [[]])

    def test_the_go_route_accepts_only_whole_days_from_1_to_90(self) -> None:
        setting = console_tune.SETTINGS[(console_tune.SETTINGS_PAGE, github_unlock.UNLOCK_DAYS_KEY)]
        self.assertEqual(setting.document, "accounts")
        for value in ("0", "91", "2.5"):
            with self.subTest(value=value):
                self.assertIsInstance(setting.validate(value), console_tune.Refused)
        self.assertEqual([setting.validate(value) for value in ("1", "90")], [1, 90])
