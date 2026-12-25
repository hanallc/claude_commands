"""Test the Studio picture tabs and the avatar file reads."""
from __future__ import annotations

import os
import re
import tempfile
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.agents.remote import local_machine
from scripts.production import list_records
from scripts.production import staff
from scripts.review_links import change_page, list_page, page_frame, save_fault, studio_page
from scripts.review_links.browser_test_support import MarionetteFirefox, UNTIL_SCRIPT, firefox_probe_results, shared_firefox


def producer(identity: str, name: str) -> staff.StaffRow:
    return staff.StaffRow(staff.StaffId(identity), "producer", name, staff.StaffRoot(),
                          current_session=staff.StaffId(identity))


MORTY = producer("01a18dbb-7e8f-7641-b3dd-bb2071ab9d7a", "morty")
DWIGHT = producer("920b0a64-6eee-479e-8c07-e03e4dcd4ef6", "dwight")
BOB = producer("a898cb38-dbac-4751-b72b-d0b14ab9c38d", "bob")
BRAIN = replace(producer("01a19d07-c162-7b43-bb48-3ee6c913b3f0", "brain"), unknown_fields={staff.LEGACY_PRODUCER_MARK: "opus"})
SHOWRUNNER = staff.StaffRow(staff.StaffId("20b0427d-945b-4c40-bb24-a6bec83dd648"), "showrunner", "sdlc",
                            staff.StaffRoot(), current_session=staff.StaffId("20b0427d-945b-4c40-bb24-a6bec83dd648"))
# A producer with List rows and no staff row.
GHOST = staff.StaffId("0f0f0f0f-0000-4000-8000-000000000001")
MEMBERS = staff.StaffSnapshot((MORTY, DWIGHT, BOB, BRAIN, SHOWRUNNER))
TAB = re.compile(r'data-filter-value="([^"]+)" aria-pressed="[a-z]+" data-filter-count="([0-9]*)">(.*?) <b>')


def tab_parts(markup: str) -> list[tuple[str, str, str]]:
    """Return the value, the count and the label of each tab."""
    return [cast(tuple[str, str, str], found.groups()) for found in TAB.finditer(markup)]


def last(numbers: tuple[str, ...]) -> str:
    return numbers[-1]


class StudioPageTests(unittest.TestCase):
    avatars: Path = Path()
    settings: Path = Path()

    @override
    def setUp(self) -> None:
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="studio-page-test-"))).resolve()
        self.avatars = temporary / "avatars"
        configuration = temporary / "config"
        configuration.mkdir()
        self.settings = configuration / "review_links.conf"
        _ = self.settings.write_text(f"studio_avatar_root={self.avatars}\npage_typing_quiet_seconds=2\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(configuration)})))

    def picture(self, folder: str, number: str, sizes: tuple[str, ...] = studio_page.SIZES) -> None:
        (self.avatars / folder).mkdir(parents=True, exist_ok=True)
        for size in sizes:
            _ = (self.avatars / folder / f"{number}-{size}.webp").write_bytes(b"RIFF" + number.encode())

    def markup(self, producers: Counter[list_records.ItemOwner]) -> str:
        identities = studio_page.producer_ids(MEMBERS, producers)
        counts = Counter({f"staff:{identity}": count for identity, count in producers.items()})
        counts["all"] = producers.total()
        return studio_page.tabs(list_page.staff_chips(MEMBERS, identities, counts), "all")

    def tabs(self, producers: Counter[list_records.ItemOwner]) -> list[tuple[str, str, str]]:
        return tab_parts(self.markup(producers))

    def hover_page(self, *, hover: bool) -> MarionetteFirefox:
        self.picture(DWIGHT.id, "01")
        tabs = self.markup(Counter({DWIGHT.id: 2}))
        org = studio_page.picture_html(self.avatars, DWIGHT.id, "org:dwight", 56)
        page = self.avatars.parent / "studio.html"
        content = (list_page.STYLE + studio_page.STYLE
                   + '<div data-list><div class="page-top"><div data-page-top-controls>' + tabs + '</div></div>'
                   + '<div class="org-chart"><button class="org-producer">' + org + '</button></div></div>'
                   + '<script>' + studio_page.PICTURE_SCRIPT + '</script>')
        _ = page.write_bytes(change_page.document(content.replace(studio_page.AVATAR_PATH, self.avatars.as_uri())))
        browser = shared_firefox()

        def pointer(script: str) -> None:
            _ = browser.command("Marionette:SetContext", {"value": "chrome"})
            try:
                _ = browser.script(script, [])
            finally:
                _ = browser.command("Marionette:SetContext", {"value": "content"})

        self.addCleanup(pointer, 'Services.prefs.clearUserPref("ui.primaryPointerCapabilities")')
        # Firefox uses bits for coarse (1), fine (2) and hover (4).
        pointer(f'Services.prefs.setIntPref("ui.primaryPointerCapabilities",{6 if hover else 1})')
        _ = self.enterContext(browser.page(page.as_uri(), 960, 480, reduced_motion=True))
        browser.wait_for_load(page.as_uri())
        return browser

    def point_at(self, browser: MarionetteFirefox, selector: str) -> None:
        point = cast(dict[str, int], browser.script("""
const box=document.querySelector(arguments[0]).getBoundingClientRect();
return {x:Math.round(box.x+box.width/2),y:Math.round(box.y+box.height/2)};
""", [selector]))
        _ = browser.command("WebDriver:PerformActions", {"actions": [{
            "type": "pointer", "id": "mouse", "parameters": {"pointerType": "mouse"},
            "actions": [{"type": "pointerMove", "duration": 0, **point}]}]})

    def test_hover_grows_the_picture_beyond_the_frozen_controls_and_chart(self) -> None:
        browser = self.hover_page(hover=True)
        for selector in (".studio-tabs img", ".org-producer img"):
            self.point_at(browser, selector)
            self.assertEqual(browser.script("""
const picture=document.querySelector(arguments[0]), preview=document.querySelector('.studio-preview:popover-open');
if(!preview) return 'missing preview';
const box=preview.getBoundingClientRect(), size=picture.getBoundingClientRect().width;
if(box.width!==size*2.5 || box.height!==box.width) return 'wrong size';
if(!preview.currentSrc.endsWith('-256.webp')) return preview.currentSrc;
preview.style.pointerEvents='auto';
const corner=document.elementFromPoint(box.x+box.width/10,box.y+box.height/10)===preview;
if(corner!==picture.matches('.studio-tabs img')) return 'wrong shape';
if(document.elementFromPoint(box.x+2,box.y+2)===preview) return 'square corner';
const visible=document.elementFromPoint(box.right-2,box.y+box.height/2)===preview &&
              document.elementFromPoint(box.x+box.width/2,box.bottom-2)===preview;
preview.style.pointerEvents='';
return visible ? 'visible' : 'clipped';
""", [selector]), "visible", selector)

    def test_no_hover_keeps_the_picture_at_its_original_size(self) -> None:
        browser = self.hover_page(hover=False)
        for selector in (".studio-tabs img", ".org-producer img"):
            width = "return document.querySelector(arguments[0]).getBoundingClientRect().width"
            before = browser.script(width, [selector])
            self.point_at(browser, selector)
            self.assertEqual(browser.script(width, [selector]), before)
            self.assertFalse(browser.script("return !!document.querySelector('.studio-preview')", []))

    def test_pause_and_resume_survive_a_pending_pause(self) -> None:
        page = """<!doctype html><body><div data-studio-view></div><div data-org-view>
<div class="org-col"><div data-staff-id="unit"><span class="org-name">Studio</span>
<button data-pause-member="unit" aria-checked="true">Run</button></div>
<div data-staff-id="child"><span class="org-name">Child</span>
<button data-pause-member="child" aria-checked="false">Run</button></div>
<div data-pause-progress hidden><progress></progress><span role="status"></span></div></div></div>
<script>""" + page_frame.HELD_SEND_SCRIPT + studio_page.org_script("Studio") + """
(async()=>{""" + UNTIL_SCRIPT + """
 const send=fetch,failures=[],posts=[];
 let release;
 window.fetch=async(url,options)=>{
  if(url.endsWith('/confirm')) return Response.json({});
  if(!url.endsWith('/pause-actions.json')) return new Promise(()=>{});
  const {verb}=JSON.parse(options.body);
  posts.push(verb);
  if(verb==='pause') await new Promise(resolve=>{release=resolve;});
  return Response.json({state:'done',members:{unit:verb==='resume'}});
 };
 try{
  const button=document.querySelector('[data-pause-member]');
  const child=document.querySelector('[data-pause-member=child]');
  button.click();
  button.click();
  child.click();
  const keys=()=>Object.keys(localStorage).filter(key=>key.startsWith('console-save:'));
  if(keys().length!==3 || posts.join()!=='pause') throw Error('Each Resume must wait in the store.');
  if(button.getAttribute('aria-checked')!=='true') throw Error('The second press did not show Resume.');
  release();
  await until(()=>!keys().length,'The commands did not finish.');
  if(posts.join()!=='pause,resume,resume' || button.getAttribute('aria-checked')!=='true')
   throw Error('The commands lost their order.');
 }catch(error){failures.push(String(error));}
 await send('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    def test_an_org_chart_that_does_not_load_names_the_cause(self) -> None:
        page = """<!doctype html><body><div data-studio-view><button data-studio-view-button="org-chart">Org</button></div>
<div data-org-view></div>
<script>""" + save_fault.SCRIPT + """
const content=document.body,actionPath='/studio',listRequestSignal=()=>undefined;
""" + page_frame.HELD_SEND_SCRIPT + studio_page.org_script("Studio") + """
(async()=>{""" + UNTIL_SCRIPT + """
 const send=fetch,failures=[],line=()=>orgView.querySelector('.org-failure')?.textContent;
 try{
  for(const [answer,reason] of [[()=>Promise.reject(new TypeError('Lost.')),'the Studio does not answer'],
                                [()=>Promise.resolve(new Response('',{status:500})),'of a fault in the Studio'],
                                [()=>Promise.resolve(new Response('',{status:502})),'the Studio does not answer'],
                                [()=>Promise.resolve(new Response('',{status:503,headers:{'X-Save-Fault':'no_answer'}})),'the Studio does not answer'],
                                [()=>Promise.resolve(new Response('',{status:503,headers:{'X-Save-Fault':'other'}})),'of a fault in the Studio']]){
   window.fetch=answer;
   orgView.replaceChildren();
   document.querySelector('[data-studio-view-button]').click();
   await until(line,'The page shows no text.');
   if(line()!=='The org chart is not here yet, because '+reason+'. You do nothing.') failures.push(line());
  }
 }catch(error){failures.push(String(error));}
 await send('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        self.assertEqual(firefox_probe_results(page.encode()), [[]])

    def test_tabs_put_all_first_then_each_active_producer_by_name(self) -> None:
        markup = self.markup(Counter({DWIGHT.id: 2, GHOST: 1}))
        self.assertTrue(markup.startswith('<div class="studio-tabs"><div class="record-filter-row" role="group"'
                                          + ' aria-label="Producer" data-filter-row="producer">'))
        self.assertEqual([(value, count) for value, count, _ in tab_parts(markup)],
                         [("all", "3"), (f"staff:{BOB.id}", "0"), (f"staff:{DWIGHT.id}", "2"),
                          (f"staff:{MORTY.id}", "0"), (f"staff:{GHOST}", "1")])
        self.assertIn('<span class="studio-name">dwight</span>', markup)
        self.assertEqual(tab_parts(markup)[-1][2].rsplit('<span class="studio-name">', 1)[1],
                         f'{staff.NAME_UNAVAILABLE}</span>', "A producer with no staff row shows a name, never the id.")
        self.assertNotIn(BRAIN.id, markup)
        self.assertNotIn(SHOWRUNNER.id, markup)

    def test_a_tab_without_a_complete_picture_shows_the_initial_in_a_circle(self) -> None:
        initials = [('<span class="studio-initial" aria-hidden="true">' + letter + '</span>'
                     + f'<span class="studio-name">{name}</span>')
                    for letter, name in (("A", "All"), ("B", "bob"), ("D", "dwight"), ("M", "morty"))]
        self.assertEqual([label for _, _, label in self.tabs(Counter())], initials)
        self.picture("all", "01")
        self.picture(BOB.id, "01", ("64", "128"))
        (self.avatars / DWIGHT.id).symlink_to(self.avatars / "all", target_is_directory=True)
        (self.avatars / MORTY.id).mkdir()
        for size in studio_page.SIZES:
            (self.avatars / MORTY.id / f"01-{size}.webp").symlink_to(self.avatars / "all" / f"01-{size}.webp")
        labels = [label for _, _, label in self.tabs(Counter())]
        self.assertIn('<img data-keep-src="all"', labels[0])
        self.assertEqual(labels[1:], initials[1:])

    def test_each_render_picks_one_complete_picture_with_the_chooser(self) -> None:
        for number in ("01", "02", "03"):
            self.picture(DWIGHT.id, number)
        self.picture(DWIGHT.id, "04", ("64", "256"))
        for name in ("5-64.webp", "06-32.webp", "notes.txt"):
            _ = (self.avatars / DWIGHT.id / name).write_bytes(b"RIFF")
        with patch.object(studio_page, "choice", side_effect=last) as chooser:
            tabs = self.tabs(Counter({DWIGHT.id: 1}))
        chooser.assert_called_once_with(("01", "02", "03"))
        base = f"{studio_page.AVATAR_PATH}/{DWIGHT.id}/03-"
        self.assertEqual(tabs[-2][2],
                         f'<img data-keep-src="staff:{DWIGHT.id}" src="{base}128.webp"'
                         + f' srcset="{base}64.webp 64w, {base}128.webp 128w, {base}256.webp 256w"'
                         + ' sizes="88px" width="88" height="88" alt=""><span class="studio-name">dwight</span>')

    def test_avatar_reads_only_a_named_picture_below_the_root(self) -> None:
        self.picture("all", "01")
        self.assertEqual(studio_page.avatar("all/01-64.webp"), b"RIFF01")
        _ = (self.avatars / "all" / "02-64.webp").write_bytes(b"x" * (studio_page.MAX_AVATAR_BYTES + 1))
        _ = (self.avatars / "all" / "03-64.webp").write_bytes(b"")
        (self.avatars / "all" / "04-64.webp").symlink_to(self.avatars / "all" / "01-64.webp")
        (self.avatars / BOB.id).symlink_to(self.avatars / "all", target_is_directory=True)
        for name in ("all/1-64.webp", "all/01-32.webp", "all/01-64.png", "../all/01-64.webp", "all/../01-64.webp",
                     "bob/01-64.webp", "all/09-64.webp", "all/02-64.webp", "all/03-64.webp", "all/04-64.webp",
                     f"{BOB.id}/01-64.webp", "all/01-64.webp/extra"):
            with self.subTest(name=name), self.assertRaises(FileNotFoundError):
                _ = studio_page.avatar(name)

    def test_the_avatar_root_is_absolute_or_in_the_list_producer_folder(self) -> None:
        home = self.avatars.parent / "home"
        _ = self.settings.write_text("studio_avatar_root=~/pictures\npage_typing_quiet_seconds=2\n")
        with patch.dict(os.environ, {"HOME": str(home)}):
            self.assertEqual(studio_page.avatar_root(), home / "pictures")
        _ = self.settings.write_text("studio_avatar_root=mockups/avatars\npage_typing_quiet_seconds=2\n")
        folder = self.avatars.parent / "keeper"
        keeper = replace(MORTY, doc=staff.LiveDoc(local_machine(), folder))
        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((keeper,))),
              patch.object(staff, "list_keeper_id", return_value=keeper.id)):
            self.assertEqual(studio_page.avatar_root(), folder / "mockups/avatars")
        with patch.object(staff, "list_keeper_id", side_effect=staff.ListKeeperUnset("the value is empty")), \
                self.assertRaises(ValueError):
            _ = studio_page.avatar_root()


if __name__ == "__main__":
    _ = unittest.main()
