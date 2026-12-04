"""Test refresh and recovery on the For you page."""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from scripts.for_you.action import ActionStore
from scripts.lint.memory_test_support import write_config_fixture
from scripts.review_links import for_you, for_you_page
from scripts.review_links.test_page_frame import window_probe_results


class ForYouPageTests(unittest.TestCase):
    def test_each_kind_shows_its_close_line_next_to_clear(self) -> None:
        row = for_you.ForYouRow("action/fixture", "action", "Restore GitHub access", "github-warmup", "mac", "",
                               "fixture", "GitHub access expired on the Mac.", "", "", "open", "manual", "")
        auto = for_you_page.card(replace(row, card_kind=for_you.GITHUB_ACCESS_CARD))
        store = ActionStore(Path(self.enterContext(tempfile.TemporaryDirectory())))
        word = store.add(title="Hana waits for your word", command="yes (type in the hana tab)",
                         machine="natedev", cwd="/fixture/repo", requested_by="fixture",
                         reason="The user must answer.", waits="Release", concerns="hana",
                         dedupe_key="hana-word-release")
        manual = for_you_page.card(for_you.action_row(word, "fixture"))
        for markup, message in ((auto, "Closes by itself when GitHub access works on the Mac."),
                                (manual, "You clear this card when it is done.")):
            self.assertIn(f"{message}</span><button", markup)
            self.assertIn("data-for-you-clear>Clear</button>", markup)
        self.assertIn("Type in the hana tab.", manual)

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
