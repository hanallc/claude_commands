"""Check the shared console setting controls."""

from collections.abc import Callable
from contextlib import ExitStack
from decimal import Decimal
from html.parser import HTMLParser
import json
from pathlib import Path
import shutil
import unittest
from typing import cast, override
from unittest.mock import patch

from scripts.review_links import console_theme, page_frame, setting_controls
from scripts.review_links.browser_test_support import firefox_probe_results

class SwitchMarkup(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.switches: list[tuple[str, dict[str, str | None]]] = []
        self.styles: list[str] = []
        self.in_style: bool = False

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.in_style = tag == "style"
        attributes = dict(attrs)
        if attributes.get("role") == "switch":
            self.switches.append((tag, attributes))

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag == "style":
            self.in_style = False

    @override
    def handle_data(self, data: str) -> None:
        if self.in_style:
            self.styles.append(data)


def assert_shared_switches(test: unittest.TestCase, page: bytes, *,
                           has_switches: bool | None = True, renderer_calls: int | None = None) -> None:
    """Check that the rendered page uses only the shared switch and its style."""
    markup = SwitchMarkup()
    markup.feed(page.decode())
    markup.close()
    if has_switches is not None:
        test.assertEqual(bool(markup.switches), has_switches)
    if renderer_calls is not None:
        test.assertEqual(len(markup.switches), renderer_calls, "Each switch must come from the shared renderer.")
    for tag, attrs in markup.switches:
        with test.subTest(switch=attrs.get("aria-label")):
            test.assertEqual((tag, attrs.get("class")), ("button", "setting-switch"))
            test.assertIn(attrs.get("aria-checked"), ("true", "false"))
            test.assertNotIn("style", attrs)

    styles = "".join(markup.styles)
    shared_count = styles.count(setting_controls.SWITCH_STYLE)
    if has_switches is not None or markup.switches:
        test.assertEqual(shared_count, int(bool(markup.switches)))
    else:
        test.assertLessEqual(shared_count, 1)


SWITCH_COLOR_PROBE = br"""<script>
(async()=>{
 const failures=[];
 const themes=['light','dark','contrast'];
 const pages=DOCUMENTS;
 async function inspect(html, read) {
  const frame=document.createElement('iframe');
  frame.setAttribute('sandbox','allow-same-origin');
  frame.style.cssText='display:block;width:100%;height:600px;border:0';
  frame.srcdoc=html;
  const loaded=new Promise(resolve=>frame.addEventListener('load',resolve,{once:true}));
  document.body.append(frame);
  try {
   await loaded;
   const page=frame.contentDocument, view=frame.contentWindow;
   const style=page.createElement('style');
   style.textContent='[role=switch],[role=switch]::before,[role=switch]::after{transition:none!important}';
   page.head.append(style);
   return read(page,(button,on)=>{
    button.setAttribute('aria-checked',String(on));
    const track=view.getComputedStyle(button);
    const before=view.getComputedStyle(button,'::before');
    const after=view.getComputedStyle(button,'::after');
    return {
     trackColor:track.backgroundColor, trackImage:track.backgroundImage,
     beforeColor:before.backgroundColor, beforeImage:before.backgroundImage, beforeContent:before.content,
     afterColor:after.backgroundColor, afterImage:after.backgroundImage, afterContent:after.content
    };
   });
  } finally {
   frame.remove();
  }
 }
 try {
  frameElement.style.cssText='display:block;width:100vw;height:100vh;border:0';
  const [[,reference],...documents]=pages;
  const expected=await inspect(reference,(page,colors)=>Object.fromEntries(themes.map(theme=>{
   page.documentElement.dataset.theme=theme;
   const button=page.querySelector('[role=switch]');
   page.body.style.color='var(--accent)';
   const accent=page.defaultView.getComputedStyle(page.body).color;
   const on=colors(button,true), off=colors(button,false);
   const [red,green,blue]=accent.match(/\d+/g).map(Number);
   if(on.trackColor!==accent || blue<=red || blue<=green) failures.push(theme+' switch on must use the blue accent.');
   if(off.trackColor===accent) failures.push(theme+' switch off must use a different color.');
   for(const [state,style] of [['on',on],['off',off]]) {
    if([style.trackImage,style.beforeImage,style.afterImage].some(image=>image!=='none')) {
     failures.push(theme+' shared switch ('+state+') must have no background images.');
    }
   }
   return [theme,[off,on]];
  })));
  for(const [name,markup] of documents) {
   await inspect(markup,(page,colors)=>{
    for(const theme of themes) {
     page.documentElement.dataset.theme=theme;
     for(const button of page.querySelectorAll('[role=switch]')) {
      for(const on of [false,true]) {
       const actual=colors(button,on), wanted=expected[theme][Number(on)];
       if(Object.keys(wanted).some(key=>actual[key]!==wanted[key])) {
        failures.push(name+' '+theme+' '+button.ariaLabel+' ('+(on?'on':'off')+'): '+
                      JSON.stringify(actual)+' differs from '+JSON.stringify(wanted));
       }
      }
     }
    }
   });
  }
 } catch(error) {
  failures.push(String(error));
 }
 await fetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""


def switch_color_probe(documents: list[tuple[str, str]]) -> list[list[str]]:
    """Check switch colors and background images in the actual page styles."""
    reference = ('<!doctype html><html lang="en"><head><style>' + console_theme.TOKENS
                 + setting_controls.SWITCH_STYLE + '</style></head><body>'
                 + setting_controls.switch("Example", on=False,
                     binding=setting_controls.SwitchData(setting_controls.SwitchHook.ALERT, "4"))
                 + '</body></html>')
    payload = json.dumps([("Shared switch", reference), *documents]).replace("<", "\\u003c").encode()
    probe = SWITCH_COLOR_PROBE.replace(b"DOCUMENTS", payload, 1)
    return firefox_probe_results(b'<!doctype html><html lang="en"><body>' + probe + b'</body></html>')


def cost_limit(value: str, live: str) -> str:
    return setting_controls.slider("limit", "Cost limit for gate jobs",
                                   minimum=Decimal("1.00"), maximum=Decimal("3.00"), step=Decimal("0.05"),
                                   value=Decimal(value), live=Decimal(live), decimals=2,
                                   live_note="off" if Decimal(live) == 1 else "")


def unlock_days(value: str, live: str) -> str:
    return setting_controls.slider("unlock", "GitHub unlock", minimum=Decimal(1), maximum=Decimal(90),
                                   step=Decimal(1), value=Decimal(value), live=Decimal(live), decimals=0, unit="days")


def budget() -> str:
    return setting_controls.amount_box("budget", "I am willing to pay up to", "more a month to go faster.",
                                       minimum=Decimal("0"), step=Decimal("0.01"), value=Decimal("31.36"))


def go() -> str:
    return setting_controls.go_button("limit-go", "Set the limit to 1.50 for gate jobs",
                                      page="aws_machines", key="faster_box_max_cost_ratio")


GO_PROBE = r"""<script>
(async()=>{
 const failures=[];
 const check=(condition,message)=>{if(!condition) failures.push(message);};
 const realFetch=window.fetch;
 try{
  const root=document.getElementById('limit-go'),limit=document.getElementById('limit');
  const amount=document.getElementById('budget');
  const slider=pageSettingControls.connectSlider(limit);
  const send=root.querySelector('[data-setting-go]'),confirm=root.querySelector('[data-setting-save]');
  const cancel=root.querySelector('[data-setting-cancel]'),line=root.querySelector('[data-setting-confirm]');
  const summary=root.querySelector('[data-setting-summary]'),now=limit.querySelector('.setting-slider-now');
  let calls=0,posted,finish,reportPost;
  const nextPost=()=>new Promise(resolve=>{reportPost=resolve;});
  window.fetch=(path,options)=>{
   check(path==='/console/tune','The Go button uses the shared route.');
   if(!options.method) return Promise.resolve({ok:true,json:async()=>({token:'fixture-token'})});
   calls++;
   posted=new URLSearchParams(options.body);
   check(options.method==='POST','Confirm sends a POST.');
   return new Promise(resolve=>{finish=resolve;reportPost();});
  };
  pageSettingControls.connectGo(root,slider,amount,()=>({
   newValue:slider.format(slider.value),monthlyChange:14.58
  }));

  const luminance=rgb=>{
   const channels=rgb.match(/\d+/g).map(value=>Number(value)/255);
   return channels.map(channel=>channel<=.04045 ? channel/12.92 : ((channel+.055)/1.055)**2.4)
    .reduce((sum,channel,index)=>sum+channel*[.2126,.7152,.0722][index],0);
  };
  for(const theme of ['light','dark']){
   document.documentElement.dataset.theme=theme;
   for(const button of [send,confirm]){
    const style=getComputedStyle(button);
    const ink=luminance(style.color),background=luminance(style.backgroundColor);
    check((ink+.05)/(background+.05)>=4.5,theme+' Go and Confirm text meets 4.5:1.');
   }
  }

  const track=limit.querySelector('.setting-slider-track');
  const tick=limit.querySelector('.setting-slider-tick');
  for(const [value,percent] of [[1,0],[2,50],[3,100]]){
   slider.setValue(value);
   slider.setLive(value);
   const rect=track.getBoundingClientRect();
   check(limit.style.getPropertyValue('--setting-fill')===percent+'%', 'The fill reaches '+percent+'%.');
   check(Math.abs(tick.getBoundingClientRect().left-rect.left-rect.width*percent/100)<1,
    'The live mark reaches '+percent+'%.');
  }
  slider.setValue(1.50);
  slider.setLive(1,'off');
  send.click();
  check(!line.hidden && summary.textContent==='Change from 1.00 to 1.50. The estimate changes by +$14.58 a month.',
   'Go shows one confirmation with both values and the monthly change.');
  cancel.click();
  check(line.hidden && calls===0 && document.activeElement===send,'Cancel closes the line and returns focus.');
  send.click();
  const saved=new Promise(resolve=>root.addEventListener('setting-saved',resolve,{once:true}));
  let post=nextPost();
  confirm.click();
  const controls=[send,confirm,cancel,slider.input,amount];
  check(controls.every(control=>control.disabled),'All controls are disabled during the post.');
  await post;
  check(calls===1 && posted.get('token')==='fixture-token' && posted.get('page')==='aws_machines' && posted.get('key')==='faster_box_max_cost_ratio'
   && posted.get('value')==='1.5','Confirm sends the current choice once.');
  finish({ok:true,json:async()=>({state:'saved',live_value:'1.50'})});
  await saved;
  check(line.hidden && controls.every(control=>!control.disabled),'Success restores the controls.');
  check(now.textContent==='Now 1.50' && limit.style.getPropertyValue('--setting-live')==='25%',
   'Success moves the live mark to the saved value.');

  let changes=0;
  amount.addEventListener('change',()=>{changes++;slider.setValue(amount.valueAsNumber/10);});
  amount.value='20.00';
  amount.dispatchEvent(new Event('change',{bubbles:true}));
  check(changes===1 && slider.value===2,'The amount change can set the slider.');
  send.click();
  post=nextPost();
  confirm.click();
  await post;
  finish({ok:false,json:async()=>({reason:'The setting is held.',live_value:'1.50'})});
  await new Promise(resolve=>requestAnimationFrame(resolve));
  check(root.querySelector('[data-setting-error]').textContent==='The setting is held.',
   'A refusal shows its reason.');
  check(slider.value===2 && slider.live===1.5 && now.textContent==='Now 1.50',
   'A refusal keeps the choice and live mark.');
  send.click();
  post=nextPost();
  confirm.click();
  await post;
  finish({ok:false,json:async()=>({reason:'The setting stays live.',live_value:'2.00'})});
  await new Promise(resolve=>requestAnimationFrame(resolve));
  check(root.querySelector('[data-setting-error]').textContent==='The setting stays live.',
   'A publish failure shows its reason.');
  check(slider.value===2 && slider.live===2 && now.textContent==='Now 2.00'
   && limit.style.getPropertyValue('--setting-live')==='50%','The live mark follows the server after a publish failure.');
  slider.setValue(2.25);
  send.click();
  check(summary.textContent.startsWith('Change from 2.00 to 2.25.'),'The next confirmation uses the current live value.');
  const unlock=document.getElementById('unlock'),days=pageSettingControls.connectSlider(unlock);
  days.setValue(45);
  days.setLive(60);
  check(unlock.querySelector('output').value==='45 days' && days.input.getAttribute('aria-valuetext')==='45 days'
   && unlock.querySelector('.setting-slider-now').textContent==='Now 60 days' && days.format(7)==='7 days',
   'A slider with a unit shows it after each value.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""


DAYS_PROBE = r"""<script>
(async()=>{
 const failures=[];
 const check=(condition,message)=>{if(!condition) failures.push(message);};
 const realFetch=window.fetch;
 try{
  const root=document.getElementById('days-go'),days=document.getElementById('days');
  const slider=pageSettingControls.connectSlider(days);
  const send=root.querySelector('[data-setting-go]'),confirm=root.querySelector('[data-setting-save]');
  const summary=root.querySelector('[data-setting-summary]');
  let posted;
  window.fetch=(path,options)=>{
   if(!options?.method) return Promise.resolve({ok:true,json:async()=>({token:'fixture-token'})});
   posted=new URLSearchParams(options.body);
   return Promise.resolve({ok:true,json:async()=>({state:'saved',live_value:posted.get('value')})});
  };
  pageSettingControls.connectGo(root,slider,null,()=>({
   summary:'Change from '+slider.format(slider.live)+' to '+slider.format(slider.value)+' days.'
  }));
  slider.setValue(30);
  send.click();
  check(summary.textContent==='Change from 7 to 30 days.','Go without an Amount box shows the given summary.');
  const saved=new Promise(resolve=>root.addEventListener('setting-saved',resolve,{once:true}));
  confirm.click();
  await saved;
  check(posted.get('value')==='30' && slider.live===30,'Confirm saves the days and moves the live mark.');
  check(!send.disabled && !slider.input.disabled,'Success restores the controls.');
 }catch(error){failures.push(String(error));}
 await realFetch('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""


class SettingControlsTests(unittest.TestCase):
    def test_all_console_pages_use_the_shared_switch(self) -> None:
        from scripts.accounts import accounts
        from scripts.aws_target import aws_page, machines_page as aws_machines_page
        from scripts.aws_target.ledger_test_support import CostFixture
        from scripts.build_queue import memory_feed, memory_files
        from scripts.disks import disks_page
        from scripts.disks.test_disks_page import SETTINGS as DISK_SETTINGS
        from scripts.lib import conf
        from scripts.lint.memory_test_support import write_config_fixture
        from scripts.review_links import accounts_page, alerts_page, console, list_page, machines_page
        from scripts.review_links import placement_disk, review_link, serve, settings_page
        from scripts.review_links.test_accounts_page import AccountsPageTests, sort_reading
        from scripts.review_links.test_alerts_page import AlertsPageTests
        from scripts.review_links.test_machines_page import MachinesPageTests
        from scripts.review_links.test_serve import ReviewLinksServerTests
        from scripts.whoami import github_unlock

        registry_path = Path(__file__).resolve().parents[2] / "config" / "console.conf"
        testdata = Path(__file__).with_name("testdata")

        fixture = ReviewLinksServerTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        root = fixture.root
        configuration = conf.path("console")
        placement = testdata / placement_disk.PAGE_NAME
        registry = registry_path.read_text().splitlines()
        _ = configuration.write_text("\n".join(
            f"placement_disk.file={placement}" if line.startswith("placement_disk.file=") else line
            for line in registry) + "\n")
        aws_folder, builds_folder, disks_folder = (root / name for name in ("aws", "builds", "disks"))
        for folder in (aws_folder, builds_folder, disks_folder):
            folder.mkdir()
        _ = write_config_fixture(conf.path("aws_page"), f"output_folder={aws_folder}\n")
        _ = write_config_fixture(conf.path("memory_feed"), f"output_folder={builds_folder}\n")
        _ = write_config_fixture(conf.path("disks"), f"output_folder={disks_folder}\n")
        _ = write_config_fixture(conf.path("statusline"), f"rebuild.cache={root / 'rebuilds'}\n")
        _ = shutil.copyfile(testdata / "aws-machines.html", aws_folder / aws_machines_page.PAGE_NAME)

        def render_switches(render: Callable[[], bytes]) -> tuple[bytes, int]:
            with patch.object(setting_controls, "switch", wraps=setting_controls.switch) as shared:
                page = render()
            return page, shared.call_count

        def render_accounts() -> bytes:
            case = AccountsPageTests()
            with ExitStack() as stack:
                _ = stack.callback(case.doCleanups)
                case.setUp()
                _ = stack.enter_context(patch.object(accounts, "read_status", return_value=sort_reading()))
                return accounts_page.page()

        def render_alerts() -> bytes:
            case = AlertsPageTests()
            with ExitStack() as stack:
                _ = stack.callback(case.doCleanups)
                case.setUp()
                return alerts_page.render()

        def render_aws() -> bytes:
            case = CostFixture()
            with ExitStack() as stack:
                _ = stack.callback(case.doCleanups)
                case.setUp()
                return aws_page.publish(case.state, 1_000_000, aws_folder, settings_path=case.settings).read_bytes()

        def render_machines() -> bytes:
            case = MachinesPageTests()
            with ExitStack() as stack:
                _ = stack.callback(case.doCleanups)
                return machines_page.render(case.fixture())

        def console_document(path: str) -> bytes:
            response = fixture.request(path)
            self.assertEqual(response.status, 200, response.body[:500])
            self.assertIn("text/html", response.content_type)
            return response.body

        fixture_markers = {
            "placement_disk": b"<h1>Placement disk</h1>",
            "aws_machines": b'<script type="application/json" id="machines-model">',
            "machines": b'<h1 class="page-title">Machines</h1>',
        }
        documents: list[tuple[str, str]] = []
        with (patch.object(review_link, "review_root", return_value=root),
              patch.object(review_link, "link_host", return_value="127.0.0.1"),
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(github_unlock, "read_all", return_value=()),
              patch.object(disks_page, "current_session_folders", return_value=[])):
            _, aws_switches = render_switches(render_aws)
            builds, build_switches = render_switches(lambda: memory_feed.page_document(0).encode())
            _ = (builds_folder / memory_files.PAGE_NAME).write_bytes(builds)
            _, disk_switches = render_switches(lambda: disks_page.publish(disks_folder, DISK_SETTINGS).read_bytes())
            renderers = {
                accounts_page.PAGE_PATH: render_accounts,
                alerts_page.PAGE_PATH: render_alerts,
                list_page.PAGE_PATH: lambda: list_page.render(root, include_counts=False),
                machines_page.PAGE_PATH: render_machines,
            }
            published = {"aws": aws_switches, "builds": build_switches, "disks": disk_switches}
            routes = dict(serve.CONSOLE_DOCUMENTS)
            routes["/console/"] = "console"
            pages = fixture.server.console_pages()
            settings = conf.read("console")
            self.assertIn(
                (console.ConsolePage("machines", "Machines", "server", "Machines", console.AvailablePage("/machines")),
                 "51505394-82db-43d3-a528-136f4ee38d7a"),
                [(page, settings.value(f"page.{page.identity}.owner", str, default="")) for page in pages],
            )
            identities = [page.identity for page in pages]
            self.assertEqual(identities[identities.index("builds") + 1], "machines")
            for page in pages:
                with self.subTest(page=page.identity):
                    self.assertIsInstance(page.destination, console.AvailablePage)
                    routes[cast(console.AvailablePage, page.destination).path] = page.identity
            self.assertLessEqual(set(fixture_markers), set(routes.values()))
            for path, identity in routes.items():
                with self.subTest(page=identity, path=path):
                    if identity in published:
                        document, calls = console_document(path), published[identity]
                        has_switches = None
                    else:
                        render = renderers.get(path)
                        if render is None:
                            render = lambda path=path: console_document(path)
                        has_switches = (False if path == list_page.PAGE_PATH else
                                        True if path in renderers or path == settings_page.PAGE_PATH else None)
                        document, calls = render_switches(render)
                    if identity in fixture_markers:
                        self.assertIn(fixture_markers[identity], document)
                    assert_shared_switches(self, document, has_switches=has_switches, renderer_calls=calls)
                    documents.append((identity, document.decode()))
        if shutil.which("firefox"):
            self.assertEqual(switch_color_probe(documents), [[]])

    def test_slider_renders_bounds_value_and_live_position(self) -> None:
        for choice, live, fill, mark in (("1.00", "3.00", "0%", "100%"), ("2.00", "2.00", "50%", "50%"),
                                         ("3.00", "1.00", "100%", "0%")):
            with self.subTest(choice=choice, live=live):
                markup = cost_limit(choice, live)
                self.assertIn(f'--setting-fill:{fill};--setting-live:{mark}', markup)
                self.assertIn(f'min="1.00" max="3.00" step="0.05" value="{choice}"', markup)
                self.assertIn(f'data-slider-value>{choice}</output>', markup)
                self.assertIn(f'Now {live}' + (', off' if live == "1.00" else '') + '</span>', markup)

    def test_slider_shows_its_unit_after_each_value(self) -> None:
        markup = unlock_days("30", "7")
        self.assertIn('data-unit="days"', markup)
        self.assertIn('min="1" max="90" step="1" value="30" aria-valuetext="30 days"', markup)
        self.assertIn('data-slider-value>30 days</output>', markup)
        self.assertIn('>Now 7 days</span>', markup)
        self.assertIn('data-unit=""', cost_limit("2.00", "2.00"))

    def test_amount_box_and_go_render_the_supplied_words(self) -> None:
        self.assertIn('for="budget"', budget())
        self.assertIn('I am willing to pay up to</span>', budget())
        self.assertIn('<span>$</span>', budget())
        self.assertIn('min="0" step="0.01" value="31.36"', budget())
        self.assertIn('more a month to go faster.', budget())
        self.assertIn('data-page="aws_machines" data-key="faster_box_max_cost_ratio"', go())
        self.assertIn('Set the limit to 1.50 for gate jobs</button>', go())

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the shared controls.")
    def test_go_confirms_cancels_saves_and_reports_a_refusal(self) -> None:
        markup = page_frame.template(
            '<!doctype html><html lang="en"><head><meta charset="utf-8"><style>' + console_theme.TOKENS
            + '</style>__PAGE_SETTING_CONTROLS__</head><body>' + cost_limit("1.50", "1.00") + budget() + go()
            + unlock_days("30", "30") + GO_PROBE + '</body></html>',
            "AWS Machines", "aws_machines")
        self.assertEqual(markup.count(setting_controls.SCRIPT), 1)
        self.assertEqual(markup.count(setting_controls.STYLE), 1)
        self.assertEqual(firefox_probe_results(markup.encode()), [[]])

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for the shared controls.")
    def test_go_without_an_amount_box_uses_the_given_summary(self) -> None:
        days = setting_controls.slider("days", "Days", minimum=Decimal(1), maximum=Decimal(90), step=Decimal(1),
                                       value=Decimal(7), live=Decimal(7), decimals=0)
        go_days = setting_controls.go_button("days-go", "Go", page="settings", key="github_unlock_days")
        markup = page_frame.template(
            '<!doctype html><html lang="en"><head><meta charset="utf-8"><style>' + console_theme.TOKENS
            + '</style>__PAGE_SETTING_CONTROLS__</head><body>' + days + go_days + DAYS_PROBE + '</body></html>',
            "AWS Machines", "aws_machines")
        self.assertEqual(firefox_probe_results(markup.encode()), [[]])
