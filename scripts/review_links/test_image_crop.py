"""Test the crop tool of the image zoom on private servers and files of the pages that have a feedback box."""
from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import unittest
from collections.abc import Generator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import cast

from scripts.lib.user_zone import user_zone
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import change_review, list_exchange, list_records, list_settings, record_store, staff, the_list
from scripts.production import list_destination, update_registration
from scripts.review_links import answer_sources, change_browser, image_store, images, serve
from scripts.review_links.browser_test_support import MarionetteFirefox, shared_firefox
from scripts.review_links.list_page_test_support import DWIGHT, MORTY, NOW, ListPageFixture
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture, browser_markup
from scripts.review_links.test_images import WHEN_IMAGE, ImagesServerFixture

WIDTH, HEIGHT = 1000, 600
# The WebDriver code of the Up arrow key.
ARROW_UP = chr(0xE013)
HELPERS = WHEN_IMAGE + r"""
const one = selector => document.querySelector(selector);
const tool = name => one('[data-image-zoom-tool=' + name + ']');
const zoom = one('[data-image-zoom-dialog]'), pane = one('[data-feedback-pane]');
const pageBox = () => one('[data-images] textarea[name=feedback]');
const cropping = () => tool('crop').getAttribute('aria-pressed') === 'true';
const pictures = root => root.querySelectorAll('.paste-image-preview');
// The middle of the view, as a part of the image.
const center = () => {
 const view = one('[data-image-zoom-frame]').getBoundingClientRect();
 const box = one('[data-image-zoom-frame] img').getBoundingClientRect();
 return [(view.left + view.width / 2 - box.left) / box.width, (view.top + view.height / 2 - box.top) / box.height];
};
const saved = root => root.querySelectorAll('[data-paste-image-name] img');
async function openCrop(link = '[data-images] a[data-image-zoom]') {
 one(link).click();
 await one('[data-image-zoom-frame] img').decode();
 await whenImage(() => !tool('crop').disabled);
 tool('crop').click();
}
const settle = () => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
// Hold each read of the page until arrive(). arrive() ends when the page has used the answer and reads no more.
function holdPageRead(answer) {
 const load = window.fetch, sent = Promise.withResolvers(), held = Promise.withResolvers();
 let pending = 0;
 window.fetch = async (url, options) => {
  if (options?.method === 'POST') return load(url, options);
  pending++;
  try {
   const reply = await (answer ?? load)(url, options);
   if (new URL(url, location.href).pathname === location.pathname) {
    // The whole answer is here before the test lets it arrive.
    await reply.clone?.().text();
    sent.resolve();
    await held.promise;
   }
   return reply;
  } finally { pending--; }
 };
 return {sent: sent.promise, arrive: async () => { held.resolve(); do await settle(); while (pending); }};
}
async function addPicture(card, color) {
 const drawing = document.createElement('canvas'), pen = drawing.getContext('2d');
 drawing.width = 600;drawing.height = 400;
 pen.fillStyle = color;pen.fillRect(0, 0, 600, 400);
 const link = document.createElement('a');
 link.dataset.imageZoom = '';link.href = drawing.toDataURL();
 link.innerHTML = '<img width="60" alt="A picture">';link.firstChild.src = link.href;
 card.prepend(link);await link.firstChild.decode();
 return link;
}
"""

type Box = tuple[float, float, float, float]


def draw(path: Path, size: str = f"{WIDTH}x{HEIGHT}", pattern: str = "gradient:#bed7f2-#315c32") -> None:
    _ = subprocess.run(["magick", "-seed", "1", "-size", size, pattern, str(path)], check=True, timeout=30)


@contextmanager
def firefox_page(port: int, path: str, width: int = 1440) -> Generator[MarionetteFirefox]:
    url = f"http://127.0.0.1:{port}{path}"
    browser = shared_firefox()
    with browser.single_origin_page(url, width, 1000):
        browser.wait_for_load(url)
        yield browser


def set_pointer(script: str) -> None:
    browser = shared_firefox()
    _ = browser.command("Marionette:SetContext", {"value": "chrome"})
    try:
        _ = browser.script(script, [])
    finally:
        _ = browser.command("Marionette:SetContext", {"value": "content"})


def run_script(browser: MarionetteFirefox, body: str) -> object:
    """Run the body of an async function and return its value. A failure returns its text."""
    script = f"const done=arguments[0];{HELPERS}(async()=>{{{body}}})().then(done,error=>done(String(error)));"
    result = cast(dict[str, object], browser.command("WebDriver:ExecuteAsyncScript", {"script": script, "args": []}))
    return result["value"]


@unittest.skipUnless(shutil.which("firefox"), "Firefox is required for image cropping")
class ImageCropTests(ImagesServerFixture):
    @contextmanager
    def crop_page(self, width: int = 1440, pattern: str = "gradient:#bed7f2-#315c32",
                  size: str = f"{WIDTH}x{HEIGHT}") -> Generator[MarionetteFirefox]:
        draw(self.shot, size, pattern)
        _ = self.register("Crop this image")
        with firefox_page(self.port, images.PAGE_PATH, width) as browser:
            yield browser

    def rect(self, browser: MarionetteFirefox, selector: str = "[data-crop-box]") -> Box:
        left, top, right, bottom = cast(list[float], browser.script("""
const {left,top,right,bottom}=document.querySelector(arguments[0]).getBoundingClientRect();
return [left,top,right,bottom];
""", [selector]))
        return left, top, right, bottom

    def check_rect(self, browser: MarionetteFirefox, expected: Box) -> None:
        for actual, wanted in zip(self.rect(browser), expected, strict=True):
            self.assertAlmostEqual(actual, wanted, delta=0.05)

    def drag(self, browser: MarionetteFirefox, start: tuple[float, float], move: tuple[int, int]) -> None:
        x, y = map(round, start)
        _ = browser.command("WebDriver:PerformActions", {"actions": [{
            "type": "pointer", "id": "crop-pointer", "parameters": {"pointerType": "mouse"},
            "actions": [
                {"type": "pointerMove", "origin": "viewport", "x": x, "y": y, "duration": 0},
                {"type": "pointerDown", "button": 0},
                {"type": "pointerMove", "origin": "viewport", "x": x + move[0], "y": y + move[1], "duration": 0},
                {"type": "pointerUp", "button": 0},
            ],
        }]})

    def type_keys(self, browser: MarionetteFirefox, keys: str) -> None:
        _ = browser.command("WebDriver:PerformActions", {"actions": [{
            "type": "key", "id": "crop-keys",
            "actions": [{"type": kind, "value": key} for key in keys for kind in ("keyDown", "keyUp")],
        }]})

    def press(self, browser: MarionetteFirefox, selector: str, move: tuple[int, int] = (0, 0)) -> None:
        left, top, right, bottom = self.rect(browser, selector)
        self.drag(browser, ((left + right) / 2, (top + bottom) / 2), move)

    def pasted_files(self) -> list[Path]:
        return list((self.temporary / "review-attachments" / "pasted").glob("*"))

    def picture_size(self, picture: Path) -> tuple[int, int]:
        width, height = subprocess.run(["magick", "identify", "-format", "%w %h", str(picture)],
                                       check=True, capture_output=True, text=True, timeout=30).stdout.split()
        return int(width), int(height)

    def test_a_side_a_corner_and_a_move_set_the_picture(self) -> None:
        with self.crop_page() as browser:
            self.assertEqual(run_script(browser, """
await openCrop();
return [tool('crop').getAttribute('aria-label'), document.activeElement === one('[data-crop-box]'),
        [...document.querySelectorAll('[data-crop-edge]')].map(handle => getComputedStyle(handle).cursor)];
"""), ["Crop", True, ["ns-resize", "ew-resize", "ns-resize", "ew-resize",
                      "nwse-resize", "nesw-resize", "nesw-resize", "nwse-resize"]])
            left, top, right, bottom = self.rect(browser)
            self.check_rect(browser, self.rect(browser, "[data-image-zoom-frame] img"))
            scale = WIDTH / (right - left)

            # A side moves from each place along it, and only across.
            self.drag(browser, (right - 3, top + 100), (-150, 24))
            self.check_rect(browser, (left, top, right - 150, bottom))
            self.drag(browser, (left + 3, top + 3), (120, 96))
            self.check_rect(browser, (left + 120, top + 96, right - 150, bottom))
            self.drag(browser, (left + 250, top + 200), (50, -28))
            moved = (left + 170, top + 68, right - 100, bottom - 28)
            self.check_rect(browser, moved)
            self.type_keys(browser, ARROW_UP)
            self.check_rect(browser, (moved[0], moved[1] - 1 / scale, moved[2], moved[3] - 1 / scale))

            # The crop keeps its place in the image when the zoom changes.
            _ = browser.script("document.querySelector('[data-image-zoom-tool=larger]').click()", [])
            zoomed = self.rect(browser)
            self.assertAlmostEqual(zoomed[2] - zoomed[0], (moved[2] - moved[0]) * 1.5, delta=0.05)
            self.assertEqual(run_script(browser, """
tool('use-crop').click();
await whenImage(() => saved(pane).length);
return [cropping(), zoom.open, pictures(pane).length, pictures(pageBox().form).length,
        pane.querySelector('textarea').textLength];
"""), [False, True, 1, 1, 0])
            width = round((moved[2] - left) * scale) - round((moved[0] - left) * scale)
            height = round((moved[3] - top) * scale - 1) - round((moved[1] - top) * scale - 1)
            self.assertEqual([self.picture_size(picture) for picture in self.pasted_files()], [(width, height)])

    def test_the_selection_stays_in_the_image_and_keeps_a_minimum_size(self) -> None:
        with self.crop_page() as browser:
            _ = run_script(browser, "await openCrop();")
            image = left, top, right, bottom = self.rect(browser)
            # The pointer ends outside the panel. This drag must not close the zoom.
            self.drag(browser, (left + 200, bottom - 3), (0, 150))
            self.check_rect(browser, image)
            self.drag(browser, (left + 3, top + 100), (round(right - left) + 100, 0))
            self.check_rect(browser, (right - 24, top, right, bottom))
            self.assertEqual(browser.script(
                "return document.querySelector('[data-image-zoom-dialog]').open", []), True)

    def test_cancel_and_escape_add_no_picture(self) -> None:
        with self.crop_page() as browser:
            self.assertEqual(run_script(browser, """
const press = options => document.activeElement.dispatchEvent(
 new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true, ...options}));
pageBox().value = 'Keep this feedback.';
await openCrop();
const seen = [pane.querySelector('textarea').value];
tool('cancel-crop').click();
seen.push(cropping(), pane.hidden, zoom.open);
tool('crop').click();
// Escape ends the text composition of an input method. It does not cancel the crop.
press({isComposing:true});
seen.push(cropping());
press();
seen.push(cropping(), pane.hidden, zoom.open);
press();
seen.push(zoom.open, pageBox().value, document.querySelectorAll('.paste-image-preview').length);
return seen;
"""), ["Keep this feedback.", False, True, True, True, False, True, True, False, "Keep this feedback.", 0])
            self.assertEqual(self.pasted_files(), [])

    def test_an_image_without_a_feedback_box_has_no_crop_tool(self) -> None:
        with self.crop_page() as browser:
            self.assertEqual(run_script(browser, """
await openCrop();
tool('use-crop').click();
await whenImage(() => saved(pane).length);
saved(pane)[0].click();
const preview = tool('crop').hidden;
tool('close').click();
pageBox().readOnly = true;
one('[data-images] a[data-image-zoom]').click();
return [preview, tool('crop').hidden];
"""), [True, True])

    def test_a_crop_above_the_byte_limit_becomes_smaller(self) -> None:
        limit = 60_000
        _ = write_config_fixture(self.temporary / "config" / "review_links.conf", f"new_item.max_image_bytes={limit}\n")
        with self.crop_page(pattern="plasma:fractal") as browser:
            self.assertEqual(run_script(browser, """
await openCrop();
tool('use-crop').click();
await whenImage(() => document.querySelector('[data-upload=failed],[data-reason]') || saved(pane).length);
return [saved(pane).length, document.querySelectorAll('[data-upload]').length, one('[data-crop-status]').textContent,
        [...document.querySelectorAll('.paste-image-status')].map(status => status.textContent).join(''),
        [...document.querySelectorAll('button')].filter(button => /retry|discard/i.test(button.textContent)).length];
"""), [1, 0, "", "", 0])
        [picture] = self.pasted_files()
        self.assertLessEqual(picture.stat().st_size, limit)
        width, height = self.picture_size(picture)
        self.assertLess(width, WIDTH)
        self.assertAlmostEqual(height, width * HEIGHT / WIDTH, delta=1)

    def test_a_crop_that_the_browser_cannot_make_keeps_the_selection(self) -> None:
        with self.crop_page() as browser:
            self.assertEqual(run_script(browser, """
await openCrop();
const box = one('[data-crop-box]'), before = box.style.cssText;
HTMLCanvasElement.prototype.toBlob = done => done(null);
tool('use-crop').click();
await whenImage(() => one('[data-crop-status]').textContent);
return [one('[data-crop-status]').textContent, cropping(), box.style.cssText === before,
        tool('use-crop').disabled, document.querySelectorAll('.paste-image-preview').length];
"""), ["Your browser cannot make this picture.", True, True, False, 0])

    def test_send_from_the_pane_sends_the_words_and_the_crop_once(self) -> None:
        _ = write_config_fixture(self.temporary / "config" / "review_links.conf", "undo_seconds=0\n")
        with self.crop_page() as browser:
            identity = cast(str, browser.script("return document.querySelector('[data-image]').dataset.image", []))
            wait_for_delivery = self.watch_deliveries(identity)
            _ = run_script(browser, """
await openCrop();
tool('use-crop').click();
await whenImage(() => saved(pane).length);
""")
            self.type_keys(browser, "Larger, please.")
            self.assertEqual(run_script(browser, """
const same = pageBox().value === pane.querySelector('textarea').value;
[...pane.querySelectorAll('button')].find(button => button.textContent === 'Send Feedback').click();
return [same, zoom.open];
"""), [True, False])
            wait_for_delivery(identity)
        [picture] = self.pasted_files()
        [(_, _, message)] = self.sent
        self.assertEqual((message.count("Larger, please."), message.count(picture.name)), (1, 1), message)

    def test_a_page_refresh_during_the_save_keeps_the_crop(self) -> None:
        with self.crop_page() as browser:
            self.assertEqual(run_script(browser, """
const load = window.fetch, held = Promise.withResolvers();
window.fetch = async (path, options) => {
 if (path === '/console/pasted-image') await held.promise;
 return load(path, options);
};
await openCrop();
tool('use-crop').click();
await whenImage(() => pictures(pane).length);
window.boxBefore = pageBox();
document.dispatchEvent(new Event('visibilitychange'));
await settle();
const seen = [window.boxBefore.isConnected, pictures(pane).length, saved(pane).length];
held.resolve();
await whenImage(() => saved(pane).length && saved(pageBox().form).length);
return seen;
"""), [True, 1, 0])
            self.type_keys(browser, "Larger, please.")
            self.assertEqual(run_script(browser, """
tool('close').click();
await whenImage(() => !window.boxBefore.isConnected && pageBox() && saved(pageBox().form).length);
const box = pageBox();
return [box.value.split('\\n')[0], box.textLength, pictures(box.form).length, saved(box.form).length];
"""), ["Larger, please.", len("Larger, please."), 1, 1])

    def test_a_narrow_window_puts_the_crop_in_the_box_of_the_page(self) -> None:
        with self.crop_page(width=800) as browser:
            self.assertEqual(run_script(browser, """
await openCrop();
const shown = [pane.hidden, cropping()];
tool('use-crop').click();
await whenImage(() => saved(pageBox().form).length);
return [...shown, pane.hidden, pictures(pageBox().form).length, document.activeElement === tool('crop')];
"""), [True, True, True, 1, True])

    def test_a_press_reaches_each_control_at_each_width(self) -> None:
        draw(self.shot)
        _ = self.register("Crop this image")
        for width in (1440, 800, 390):
            with self.subTest(width=width), firefox_page(self.port, images.PAGE_PATH, width) as browser:
                _ = run_script(browser, """
window.pressed = [];
zoom.addEventListener('pointerdown', event => {
 const control = event.target.closest('[data-crop-edge],[data-image-zoom-tool]');
 pressed.push(control?.dataset.cropEdge ?? control?.dataset.imageZoomTool);
}, true);
await openCrop();
""")
                edges = ["n", "e", "s", "w", "nw", "ne", "sw", "se"]
                controls = {edge: f"[data-crop-edge={edge}]" for edge in edges}
                controls |= {name: f"[data-image-zoom-tool={name}]" for name in ("cancel-crop", "use-crop")}
                for name, selector in controls.items():
                    left, top, right, bottom = self.rect(browser, selector)
                    self.assertTrue(0 <= left < right <= width and 0 <= top < bottom <= 1000, (name, left, top, right, bottom))
                for edge in edges:
                    self.press(browser, controls[edge])
                self.assertEqual(browser.script("return pressed", []), edges)
                left, top, right, bottom = self.rect(browser)
                self.press(browser, controls["w"], (40, 0))
                self.check_rect(browser, (left + 40, top, right, bottom))
                self.press(browser, controls["ne"], (-30, 36))
                self.check_rect(browser, (left + 40, top + 36, right - 30, bottom))
                self.press(browser, controls["cancel-crop"])
                self.assertEqual(run_script(browser, "return [cropping(), zoom.open];"), [False, True])
                self.press(browser, "[data-image-zoom-tool=crop]")
                self.press(browser, controls["use-crop"])
                self.assertEqual(run_script(browser, """
await whenImage(() => saved(document).length);
return [cropping(), zoom.open];
"""), [False, True])

    def test_the_tip_of_crop_shows_in_the_window(self) -> None:
        draw(self.shot)
        _ = self.register("Crop this image")
        # The test browser has a coarse pointer, and a tip needs hover. Firefox uses bits for fine (2) and hover (4).
        set_pointer("Services.prefs.setIntPref('ui.primaryPointerCapabilities', 6)")
        self.addCleanup(set_pointer, "Services.prefs.clearUserPref('ui.primaryPointerCapabilities')")
        for width in (1440, 390):
            with self.subTest(width=width), firefox_page(self.port, images.PAGE_PATH, width) as browser:
                _ = run_script(browser, """
one('[data-images] a[data-image-zoom]').click();
await whenImage(() => !tool('crop').disabled);
""")
                left, top, right, bottom = self.rect(browser, "[data-image-zoom-tool=crop]")
                _ = browser.command("WebDriver:PerformActions", {"actions": [{
                    "type": "pointer", "id": "crop-pointer", "parameters": {"pointerType": "mouse"},
                    "actions": [{"type": "pointerMove", "origin": "viewport", "x": round((left + right) / 2),
                                 "y": round((top + bottom) / 2), "duration": 0}],
                }]})
                self.assertEqual(run_script(browser, """
const tip = tool('crop').querySelector('[data-image-zoom-tip]'), box = tip.getBoundingClientRect();
// Each corner must show: no panel cuts it, and nothing covers it.
tip.style.pointerEvents = 'auto';
tip.style.borderRadius = '0';
const corners = [[box.left + 1, box.top + 1], [box.right - 1, box.top + 1],
                 [box.left + 1, box.bottom - 1], [box.right - 1, box.bottom - 1]];
return [tip.textContent, getComputedStyle(tip).visibility,
        corners.every(([x, y]) => document.elementFromPoint(x, y) === tip)];
"""), ["Crop", "visible", True])

    def test_a_crop_stays_in_the_side_and_area_limits(self) -> None:
        with self.crop_page() as browser:
            for limits, largest in (("side:500", (500, 300)), (f"pixels:{WIDTH * HEIGHT}", (WIDTH, HEIGHT))):
                with self.subTest(limits=limits):
                    before = set(self.pasted_files())
                    _ = run_script(browser, f"""
if (!zoom.open) await openCrop();
else tool('crop').click();
const count = saved(pane).length;
Object.assign(document.pastedPictures, {{side:8192, pixels:1e9, {limits}}});
tool('use-crop').click();
await whenImage(() => saved(pane).length > count);
""")
                    [picture] = set(self.pasted_files()) - before
                    width, height = self.picture_size(picture)
                    self.assertTrue(width <= largest[0] and height <= largest[1], (width, height))
                    # ImageMagick refuses an area at the limit.
                    self.assertLess(width * height, WIDTH * HEIGHT)
                    self.assertAlmostEqual(height, width * HEIGHT / WIDTH, delta=1)

    def test_the_server_accepts_the_largest_crop_of_the_page(self) -> None:
        with self.crop_page(pattern="xc:#315c32", size="8000x4000") as browser:
            self.assertEqual(run_script(browser, """
await openCrop();
tool('use-crop').click();
await whenImage(() => saved(pane).length || one('[data-reason],[data-upload=failed]'));
return [saved(pane).length, [...document.querySelectorAll('.paste-image-status')].map(status => status.textContent).join('')];
"""), [1, ""])
        [picture] = self.pasted_files()
        width, height = self.picture_size(picture)
        self.assertGreater(width, 7990)
        self.assertAlmostEqual(height, width / 2, delta=1)

    def test_a_magnified_image_keeps_its_place_when_the_pane_opens_and_closes(self) -> None:
        with self.crop_page() as browser:
            seen = cast(list[list[float]], run_script(browser, """
one('[data-images] a[data-image-zoom]').click();
await one('[data-image-zoom-frame] img').decode();
await whenImage(() => !tool('crop').disabled);
for (let step = 0; step < 4; step++) tool('larger').click();
const frame = one('[data-image-zoom-frame]');
frame.scrollTo(frame.scrollWidth * .5, frame.scrollHeight * .4);
const seen = [center()], width = frame.clientWidth;
tool('crop').click();
seen.push(center(), [frame.clientWidth < width ? 1 : 0]);
tool('cancel-crop').click();
return [...seen, center()];
"""))
            start, cropped, narrower, after = seen
            self.assertEqual(narrower, [1])
            for place in (cropped, after):
                for actual, wanted in zip(place, start, strict=True):
                    self.assertAlmostEqual(actual, wanted, delta=0.002)

    def test_a_removed_card_stays_until_the_pane_closes_and_keeps_its_draft(self) -> None:
        with self.crop_page() as browser:
            [record] = images.records(self.root)
            images.delete(self.root, record["id"])
            self.assertEqual(run_script(browser, """
const box = window.boxBefore = pageBox(), read = holdPageRead();
document.dispatchEvent(new Event('visibilitychange'));
await read.sent;
await openCrop();
await read.arrive();
const seen = [box.isConnected];
tool('use-crop').click();
await whenImage(() => saved(pane).length);
document.dispatchEvent(new Event('visibilitychange'));
await read.arrive();
return [...seen, box.isConnected];
"""), [True, True])
            self.type_keys(browser, "Larger, please.")
            self.assertEqual(run_script(browser, """
tool('close').click();
await whenImage(() => !window.boxBefore.isConnected);
const words = [...document.querySelectorAll('[data-images] textarea[name=feedback]')].map(box => box.value).join();
return [Boolean(one('[id^=image-draft-]')), words.split('Larger, please.').length - 1, pictures(one('[data-images]')).length];
"""), [True, 1, 1])


@unittest.skipUnless(shutil.which("firefox"), "Firefox is required for image cropping")
class ChangesPageCropTests(ReviewLinksServerFixture):
    def test_a_crop_of_a_change_goes_to_its_box(self) -> None:
        case = self.review_fixture(changes=1)
        shot = case.fixture.temporary / "change.png"
        draw(shot)
        _ = change_review.edit_row(case.fixture.review_list, "C1", change_review.KeepRowText(), date(2026, 11, 1),
                                   case.fixture.production, image=image_store.register_change(shot))
        markup = change_browser.render(change_browser.page_at(case.root, "/console/changes.html"), case.status).decode()
        # The page is a file, so the picture is in the page.
        data = "data:image/png;base64," + base64.b64encode(shot.read_bytes()).decode()
        page = case.fixture.temporary / "changes.html"
        _ = page.write_text(re.sub(r"/change-images/[^\"]+", data, markup), encoding="utf-8")
        browser = shared_firefox()
        with browser.page(page.as_uri(), 1440, 1000):
            browser.wait_for_load(page.as_uri())
            self.assertEqual(run_script(browser, """
// The page is a file, so no server saves the picture.
const box = one('section[data-type=changes] textarea[name=feedback]'), load = window.fetch;
window.fetch = async (url, options) => url === '/console/pasted-image'
 ? Response.json({path:'/pasted/0123456789abcdef0123.png'}) : load(url, options);
await openCrop('section[data-type=changes] a[data-image-zoom]');
const shown = [pane.hidden, [...pane.querySelectorAll('button')].map(button => button.textContent.trim())];
tool('use-crop').click();
await whenImage(() => pictures(box.form).length);
const buttons = [...box.form.querySelectorAll('button[name=outcome]')].map(button => button.textContent.trim());
return [shown[0], shown[1].join() === buttons.join(), buttons.length > 0, pictures(pane).length, pictures(box.form).length];
"""), [False, True, True, 1, 1])

    def test_a_refresh_of_the_changes_waits_until_the_pane_closes(self) -> None:
        case = self.review_fixture(changes=1)
        markup = change_browser.render(change_browser.page_at(case.root, "/console/changes.html"), case.status).decode()
        page = case.fixture.temporary / "changes.html"
        _ = page.write_text(markup, encoding="utf-8")
        browser = shared_firefox()
        with browser.page(page.as_uri(), 1440, 1000):
            browser.wait_for_load(page.as_uri())
            self.assertEqual(run_script(browser, """
const box = one('section[data-type=changes] textarea[name=feedback]');
const link = await addPicture(box.form.parentElement, 'red'), read = holdPageRead(async () => new Response(FRESH));
document.dispatchEvent(new Event('visibilitychange'));
await read.sent;
link.id = 'picture';
await openCrop('#picture');
await read.arrive();
const stays = box.isConnected;
tool('close').click();
await whenImage(() => !box.isConnected);
return [stays, one('[data-review-content]').textContent.includes('Renumbered moves')];
""".replace("FRESH", json.dumps(markup.replace("Numbered moves", "Renumbered moves")))), [True, True])


@unittest.skipUnless(shutil.which("firefox"), "Firefox is required for image cropping")
class ReviewPageCropTests(ReviewLinksServerFixture):
    def test_a_removed_review_stays_until_the_pane_closes_and_keeps_its_draft(self) -> None:
        case = self.review_fixture(changes=1)
        case.use_legacy_change_index()
        page = case.fixture.temporary / "review.html"
        _ = page.write_bytes(serve.with_image_tools(browser_markup(case.root).encode()))
        browser = shared_firefox()
        with browser.page(page.as_uri(), 1440, 1000):
            browser.wait_for_load(page.as_uri())
            self.assertEqual(run_script(browser, """
const row = one('[data-list-item][data-type=change]'), key = row.dataset.key, load = window.fetch;
const form = () => one('[data-review] [data-review-form]'), times = (text, part) => text.split(part).length - 1;
row.querySelector('.list-toggle').click();
await whenImage(form);
const link = await addPicture(form().parentElement, 'red'), index = JSON.parse(one('[data-review-index]').textContent);
link.id = 'picture';
index.r = index.r.filter(entry => entry[0] !== key);
// The server has no review with this key. It saves the picture.
window.fetch = async (url, options) => url === '/console/pasted-image'
 ? Response.json({path:'/pictures/0123456789abcdef0123.png'}) : load(url, options);
const facts = window.pageRefreshFacts();
const read = holdPageRead(async (url, options) => {
 if (new URL(url, location.href).searchParams.has('body')) return load(url, options);
 facts.sequence++;
 return {ok:true, json:async () => ({version:'removed', index, facts:{...facts}})};
});
document.dispatchEvent(new Event('visibilitychange'));
await read.sent;
await openCrop('#picture');
await read.arrive();
const box = form().elements.feedback, seen = [box.isConnected];
tool('use-crop').click();
await whenImage(() => saved(pane).length);
const field = pane.querySelector('textarea');
field.value = 'Larger, please.\\n' + field.value;
field.dispatchEvent(new Event('input', {bubbles:true}));
document.dispatchEvent(new Event('visibilitychange'));
await read.arrive();
seen.push(box.isConnected);
const refreshed = new Promise(resolve => one('[data-review]').addEventListener('review-refreshed', resolve, {once:true}));
tool('close').click();
await refreshed;
await whenImage(form);
await settle();
const words = form().elements.feedback.value;
return [...seen, one('[data-review]').dataset.version, times(words, 'Larger, please.'), times(words, 'Image: ')];
"""), [True, True, "removed", 1, 1])

    def test_the_pane_follows_the_box_when_a_body_read_replaces_the_card(self) -> None:
        case = self.review_fixture(changes=1)
        case.use_legacy_change_index()
        page = case.fixture.temporary / "review.html"
        _ = page.write_bytes(serve.with_image_tools(browser_markup(case.root).encode()))
        browser = shared_firefox()
        with browser.page(page.as_uri(), 1440, 1000):
            browser.wait_for_load(page.as_uri())
            self.assertEqual(run_script(browser, """
const form = () => one('[data-review] [data-review-form]'), times = (text, part) => text.split(part).length - 1;
one('[data-list-item][data-type=change] .list-toggle').click();
await whenImage(form);
const link = await addPicture(form().parentElement, 'red'), before = form(), load = window.fetch;
link.id = 'picture';
const index = JSON.parse(one('[data-review-index]').textContent), facts = window.pageRefreshFacts();
const asked = Promise.withResolvers(), held = Promise.withResolvers();
// The refresh ends before the press on Crop. Its body read ends while the pane is open.
window.fetch = async (url, options) => {
 if (url === '/console/pasted-image') return Response.json({path:'/pictures/0123456789abcdef0123.png'});
 const address = new URL(url, location.href);
 if (address.pathname !== location.pathname) return load(url, options);
 if (!address.searchParams.has('body')) {
  facts.sequence++;
  return Response.json({version:'changed', index, facts});
 }
 const reply = await load(url, options), text = await reply.text();
 asked.resolve();
 await held.promise;
 return new Response(text.replace('data-review-body', 'data-review-body data-changed'),
  {headers:{'X-Review-Version':reply.headers.get('X-Review-Version')}});
};
document.dispatchEvent(new Event('visibilitychange'));
await asked.promise;
await openCrop('#picture');
const type = words => {
 const field = pane.querySelector('textarea');
 field.value = words;
 field.dispatchEvent(new Event('input', {bubbles:true}));
};
type('Larger');
held.resolve();
await whenImage(() => form() && form() !== before);
const seen = [before.isConnected, form().elements.feedback.value, pane.querySelector('textarea').value];
type('Larger, please.');
tool('use-crop').click();
await whenImage(() => saved(pane).length);
const words = form().elements.feedback.value;
seen.push(times(words, 'Larger'), times(words, 'Larger, please.'), times(words, 'Image: '), pictures(form()).length);
// The test does not send the words.
let pressed = '';
window.addEventListener('click', event => {
 const button = event.target.closest('button');
 if (button?.form !== form()) return;
 pressed = button.value;
 event.preventDefault();
}, true);
const copy = pane.querySelector('button[value]:not(:disabled)'), wanted = copy?.value;
copy?.click();
return [...seen, Boolean(wanted) && pressed === wanted, zoom.open];
"""), [False, "Larger", "Larger", 1, 1, 1, 1, True, False])


@unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
class ListItemCropTests(ListPageFixture):
    def add_picture(self) -> str:
        """Give the JavaScript that starts a crop of a picture and compares the buttons of the pane with the form."""
        return HELPERS + r"""
const cropFrom=async link=>{
 link.click();await one('[data-image-zoom-frame] img').decode();await until(()=>!tool('crop').disabled);
 tool('crop').click();
};
const checkStyle=(form,selectors,names)=>{
 for(const selector of selectors){
  const copy=pane.querySelector(selector),page=form.querySelector(selector);
  if(!copy || !page){check(false,'The pane or the form has no '+selector+'.');continue;}
  for(const name of names) check(getComputedStyle(copy)[name]===getComputedStyle(page)[name],
   selector+' has a different '+name+' in the pane: '+getComputedStyle(copy)[name]+', not '+getComputedStyle(page)[name]+'.');
 }
};
const BUTTON=['backgroundColor','color','fontSize','fontWeight','height','minHeight','paddingLeft','borderRadius'];
"""

    def test_a_crop_goes_to_the_box_of_its_own_question(self) -> None:
        list_settings.write_model(list_records.folder(MORTY.id), list_settings.Model.NEW)
        item = self.studio_team_question()
        parts = update_registration.QuestionParts(
            ask="Which color?", context="The page has two colors.", items=[], choices=["Red.", "Blue."],
            recommend="Red.")
        question = update_registration.OutstandingItem(
            since=NOW.strftime("%Y-%m-%dT%H:%M"), text=parts["ask"], question=update_registration.question_text(parts),
            asked_by=DWIGHT.id, parts=parts)
        path = record_store.default_question_folder(MORTY.id) / f"question-{DWIGHT.id}-color.md"
        record = update_registration.QuestionRecord(path, MORTY.id, DWIGHT.id, question, "open")
        update_registration.write_question_record(record)
        members = staff.snapshot()
        saved, = answer_sources.ExchangeVerifier(record, user_zone(), members).resolve(
            update_registration.staff_question_source_key(record), ())
        # This question has no saved record, so its card gets no box.
        unsaved = list_exchange.Exchange(
            list_exchange.Source.STAFF_QUESTION, f"staff/{DWIGHT.id}/other", "question",
            list_exchange.Direction.QUESTION_TO_NATE, "Which size?", NOW, DWIGHT.id, list_exchange.Nate.USER,
            list_exchange.QuestionWithoutAnswer.OPEN)
        for exchange in (saved, unsaved):
            with the_list.lock_exchange_source(exchange.source_key) as source:
                _ = the_list.file_exchanges(source, (exchange,), item.title, owner=DWIGHT.id, members=members,
                                            linked=list_destination.ListDestination(MORTY.id, item.number))
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=question")
            self.studio_review_check(self.add_picture() + r"""
const detail=await openRow(row(1)),card=words=>[...detail.querySelectorAll('[data-studio-question-card]')]
 .find(found=>found.textContent.includes(words));
const first=card('Which layout'),second=card('Which color?'),last=card('Which size?');
const box=found=>found.querySelector('textarea[name=feedback]');
await until(()=>box(first) && box(second));
const lastPicture=await addPicture(last,'blue');
await cropFrom(await addPicture(second,'red'));
tool('use-crop').click();
await until(()=>pictures(detail).length);
check(pictures(second).length===1 && pictures(detail).length===1,'The crop goes to a different box.');
check(!box(first).value,'The first box has the crop.');
tool('close').click();

// The page has the boxes of the other questions, but this card has none.
lastPicture.click();
check(tool('crop').hidden,'A card without a box has a Crop tool.');
""")

    def test_the_pane_has_the_send_buttons_of_the_item(self) -> None:
        _ = self.add("Check the crop", number=1)
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=all")
            self.studio_review_check(self.add_picture() + r"""
const item=row(1),detail=await openRow(item);
const words=detail.querySelector('[data-feedback-form] textarea[name=words]');
const names=buttons=>buttons.map(button=>button.textContent.trim()).join();
await cropFrom(await addPicture(detail.querySelector('.list-panel'),'blue'));
const sends=[...words.form.querySelectorAll('[value=question],[value=tell]')],shown=[...pane.querySelectorAll('button')];
check(sends.length===2 && names(shown)===names(sends),'The pane has the wrong buttons: '+names(shown));
checkStyle(words.form,['[value=tell]'],BUTTON);
tool('use-crop').click();
await until(()=>pictures(words.form).length===1);
""")

    def test_the_pane_has_the_button_style_of_a_question_card(self) -> None:
        _ = self.studio_team_question()
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, "#show=question")
            self.studio_review_check(self.add_picture() + r"""
const detail=await openRow(row(1)),form=()=>detail.querySelector('[data-studio-question-card] [data-review-form]');
await until(form);
await cropFrom(await addPicture(form().parentElement,'red'));
checkStyle(form(),['button[value=answer]','button[value=question]'],BUTTON);
checkStyle(form(),['.review-actions'],['display','flexWrap','alignItems','columnGap','rowGap']);
""")

    def test_the_pane_has_the_button_style_of_a_change_card(self) -> None:
        with self.studio_linked_changes_fixture():
            self.check_studio_linked_changes(self.add_picture() + r"""
await openRow(row(1));
await openChange(1);
const form=change(1).querySelector('.studio-change-card [data-review-form]');
await cropFrom(await addPicture(form.parentElement,'red'));
const sends=[...pane.querySelectorAll('button')];
check(sends.length>0,'The pane has no buttons.');
checkStyle(form,sends.map(button=>'button[value="'+button.value+'"]'),BUTTON);
checkStyle(form,['.review-actions','.review-action-group','.review-action-group>div'],
 ['display','columnGap','rowGap','borderTopWidth','paddingTop','flexWrap']);
checkStyle(form,['.review-action-group>span'],['display','color','fontSize','textTransform']);
""")

    def test_words_of_a_question_that_leaves_go_to_the_item_one_time(self) -> None:
        item = self.studio_team_question()
        with self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin)
            self.studio_review_check(r"""
const detail=await openRow(row(1));
await until(()=>detail.querySelector('[data-studio-question-card] textarea[name=feedback]'));
""")
            _ = the_list.close(MORTY.id, item.id, "Withdraw the question.", source=DWIGHT.name,
                               assigned_to=the_list.ListCloseCaller(DWIGHT, True))
            self.studio_review_check(self.add_picture() + r"""
const card=()=>recordDetails(row(1))?.querySelector('[data-studio-question-card]');
const box=card().querySelector('textarea[name=feedback]'),read=holdPageRead();
const type=words=>{
 const field=pane.querySelector('textarea');
 field.value=words;field.dispatchEvent(new Event('input',{bubbles:true}));
};
document.dispatchEvent(new Event('visibilitychange'));
await read.sent;
await cropFrom(await addPicture(box.form.parentElement,'red'));
type('Larger');
await read.arrive();
check(box.isConnected,'The page replaced the card while the pane was open.');
type('Larger, please.');
document.dispatchEvent(new Event('visibilitychange'));
await read.arrive();
check(box.isConnected,'The second refresh replaced the card while the pane was open.');
tool('close').click();
const message=()=>recordDetails(row(1))?.querySelector('[data-feedback-form] textarea[name=words]');
await until(()=>message() && !card());
await paint();
check(message().value==='Larger, please.','The item has the wrong words: '+JSON.stringify(message().value));
""")


if __name__ == "__main__":
    _ = unittest.main()
