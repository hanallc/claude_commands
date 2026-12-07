"""Test refresh and recovery on the For you page."""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from scripts.for_you.action import ActionStore, WordDecision
from scripts.lint.memory_test_support import write_config_fixture
from scripts.review_links import for_you, for_you_page, page_frame
from scripts.review_links.test_page_frame import window_probe_results


class ForYouPageTests(unittest.TestCase):
    def test_refusal_cards_link_to_their_source(self) -> None:
        row = for_you.ForYouRow("question/fixture", "action", "How should the unit proceed?", "", "", "",
                               "fixture", "The permission check refused the action.", "", "", "open", "automatic", "")
        for key, href, label in (("question/fixture", "/console/studio.html#item=fixture%2FL1", "Open question"),
                                 ("list-go/fixture/L1/A1", "/console/list.html#item=fixture%2FL1", "Open Go ask")):
            with self.subTest(key=key):
                markup = for_you_page.card(replace(row, key=key, command=href, question_href=href))
                self.assertIn(f'class="for-you-card" data-action="{key}"', markup)
                self.assertIn(f'href="/console/studio.html#item=fixture%2FL1">{label}</a>', markup)
                self.assertIn('data-list-linked-card aria-haspopup="dialog"', markup)
                self.assertNotIn('target=', markup)
                self.assertNotIn('/console/review.html', markup)
                self.assertNotIn("data-clear-id", markup)
                self.assertNotIn("data-for-you-clear", markup)
                self.assertNotIn("data-copy-code", markup)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the Studio overlay test.")
    def test_escape_returns_from_the_studio_item_to_for_you(self) -> None:
        place = page_frame.STUDIO_PAGE_PATH + page_frame.list_item_fragment("fixture", 1, only_item=True)
        row = for_you.ForYouRow("question/fixture", "action", "How should the unit proceed?", "", "", "",
                               "fixture", "The permission check refused the action.", "", "", "open", "automatic", "",
                               question_href=place)
        heading = page_frame.title("For you", "review", for_you_page.SCRIPT_VERSION, status_options={
            "roundTripLimit": 1, "renderLimit": 1, "readingDelay": 1, "ageLimit": 45,
        })
        page = for_you_page._render(for_you.ForYouSnapshot((row,), ()), 0, 0, heading, 120, 15)  # pyright: ignore[reportPrivateUsage]
        probe = br"""<script>
(async()=>{
 const failures=[], link=document.querySelector('[data-list-linked-card]');
 const dialog=document.querySelector('#for-you-item'), frame=dialog.querySelector('iframe');
 const url=location.href;
 const check=(ok,message)=>{if(!ok) failures.push(message);};
 const ready=new Promise(resolve=>frame.addEventListener('load',resolve,{once:true}));
 link.focus();link.click();
 await ready;
 check(dialog.open,'The Studio item opens in a dialog.');
 check(frame.contentWindow.location.pathname==='/console/studio.html','The frame opens Studio.');
 check(new URL(frame.src).searchParams.get('item')==='fixture/L1','The frame requests the linked item.');
 const editor=frame.contentDocument.querySelector('textarea');
 check(editor,'The viewer can enter an answer.');
 editor.focus();
 editor.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true}));
 await new Promise(resolve=>requestAnimationFrame(resolve));
 check(!dialog.open,'Escape closes the dialog.');
 check(location.href===url && document.activeElement===link,'For you keeps the page and restores focus.');
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = page.replace(b"</body>", probe + b"</body>", 1)
        studio = b"<!doctype html><head><title>Studio</title></head><body><main><textarea></textarea></main>"
        self.assertEqual(window_probe_results({for_you_page.PAGE_PATH: page, page_frame.STUDIO_PAGE_PATH: studio},
                                             for_you_page.PAGE_PATH, "firefox"), [[]])

    def test_each_kind_shows_its_close_line_next_to_clear(self) -> None:
        row = for_you.ForYouRow("action/fixture", "action", "Restore GitHub access", "github-warmup", "mac", "",
                               "fixture", "GitHub access expired on the Mac.", "", "", "open", "manual", "")
        auto = for_you_page.card(replace(row, card_kind=for_you.GITHUB_ACCESS_CARD))
        store = ActionStore(Path(self.enterContext(tempfile.TemporaryDirectory())))
        word = store.add(title="Hana waits for your word", command="yes (type in the hana tab)",
                         machine="natedev", cwd="/fixture/repo", requested_by="fixture",
                         reason="The user must answer.", waits="Release", concerns="hana",
                         dedupe_key="hana-word-release")
        legacy = for_you_page.card(for_you.action_row(word, "fixture"))
        manual = for_you_page.card(replace(row, title="Release waits for your Go", command="Go", tab="Release"))
        for markup, message in ((auto, "Closes by itself when GitHub access works on the Mac."),
                                (legacy, "You clear this card when it is done."),
                                (manual, "You clear this card when it is done.")):
            self.assertIn(f"{message}</span><button", markup)
            self.assertIn("data-for-you-clear>Clear</button>", markup)
        self.assertIn("Type this in the Release tab.", manual)
        self.assertIn("<p>GitHub access expired on the Mac.</p>", manual)
        self.assertIn("Type in the hana tab.", legacy)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the For you browser test.")
    def test_word_card_shows_the_decision_and_only_the_words_to_type(self) -> None:
        settings = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(settings / "review_links.conf", "page_refresh_seconds=120\n")
        _ = write_config_fixture(settings / "console.conf", "status.review.age_limit_seconds=120\n")
        row = for_you.ForYouRow("action/fixture", "action", "The image <fix> needs your go",
                               "go: finish <image> & run the checks", "natedev", "/fixture/repo",
                               "fixture", "This old reason must stay hidden.", "", "", "open", "manual", "",
                               decision=WordDecision("The team can replace <image>.",
                                                     "The team runs the checks & publishes the image.",
                                                     "The <image> change waits."),
                               tab="fusion & images")
        with (patch.dict(os.environ, {"CONF_DIR": str(settings), "USER_ZONE": "America/New_York"}),
              patch.object(for_you, "read_for_console", return_value=for_you.ForYouSnapshot((row,), ()))):
            page = for_you_page.render()

        probe = br"""<script>
(async()=>{
 const failures=[];
 const check=(ok,message)=>{if(!ok) throw new Error(message);};
 try{
  frameElement.style.width='1440px';
  document.documentElement.dataset.theme='dark';
  await new Promise(resolve=>requestAnimationFrame(resolve));
  check(innerWidth===1440,'The card uses a 1440px viewport.');
  const card=document.querySelector('article[data-action="action/fixture"]');
  const [left,right]=card.children;
  const words=left.innerText.replace(/\s+/g,' ').trim();
  check(words==='The image <fix> needs your go You approve: The team can replace <image>. '+
        'After you say go: The team runs the checks & publishes the image. '+
        'If you do nothing: The <image> change waits. You clear this card when it is done. Clear',
        'The card shows the title, three decision lines, and Clear in order.');
  check(!card.innerText.includes('This old reason must stay hidden.'),'The old reason is absent.');
  const direction=right.firstElementChild;
  const command=right.querySelector('code');
  check(direction.innerText==='Type this in the fusion & images tab.','The direction names the tab.');
  check(command.innerText==='go: finish <image> & run the checks','The box contains only the command.');
  check(direction.getBoundingClientRect().bottom<=command.getBoundingClientRect().top,
        'The direction is above the command.');
  check(left.getBoundingClientRect().right<=right.getBoundingClientRect().left,'The card has two columns.');
  check([card,left,right,command.closest('pre')].every(element=>element.scrollWidth<=element.clientWidth),
        'The card and command fit the page.');
 }catch(error){failures.push(String(error));}
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        page = page.replace(b"</body>", probe + b"</body>", 1)
        self.assertEqual(window_probe_results({for_you_page.PAGE_PATH: page},
                                             for_you_page.PAGE_PATH, "chrome"), [[]])

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for the For you browser test.")
    def test_recovered_frame_uses_the_configured_status_age_limit(self) -> None:
        settings = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(settings / "review_links.conf", "page_refresh_seconds=120\n")
        _ = write_config_fixture(settings / "console.conf", "status.review.age_limit_seconds=120\n")
        with (patch.dict(os.environ, {"CONF_DIR": str(settings), "USER_ZONE": "America/New_York"}),
              patch.object(for_you, "read_for_console", return_value=for_you.ForYouSnapshot((), ()))):
            recovered = for_you_page.render()

        setup = br"""<script>
const realFetch=window.fetch.bind(window);
window.fetch=(url,options)=>realFetch(url===location.pathname ? '/fresh' : url,options);
const realNow=Date.now.bind(Date),realInterval=window.setInterval.bind(window);
let elapsed=0,tick;
Date.now=()=>realNow()+elapsed;
window.setInterval=(fn,delay)=>delay===1000 ? (tick=fn,0) : realInterval(fn,delay);
</script>"""
        probe = br"""<script>
(async()=>{
 const failures=[];
 const check=(ok,message)=>{if(!ok) throw new Error(message);};
 const status=document.querySelector('[data-page-status]');
 try{
  check(status.dataset.state==='Failed','The frame starts with a read failure.');
  document.querySelector('[data-for-you-retry]').click();
  const end=performance.now()+5000;
  while(status.dataset.state!=='Live'){
   check(performance.now()<end,'The frame did not recover.');
   await new Promise(resolve=>requestAnimationFrame(resolve));
  }
  elapsed=46000;
  tick();
  check(status.dataset.state==='Live','The recovered frame must still be Live at 46 seconds.');
  elapsed=121000;
  tick();
  check(status.dataset.state==='Late','The recovered frame must be Late after 120 seconds.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        failed = for_you_page.unavailable().replace(b"</head>", setup + b"</head>", 1)
        failed = failed.replace(b"</body>", probe + b"</body>", 1)
        self.assertEqual(window_probe_results({for_you_page.PAGE_PATH: failed, "/fresh": recovered},
                                              for_you_page.PAGE_PATH, "chrome"), [[]])
