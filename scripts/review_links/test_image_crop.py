"""Test the crop tool of the image zoom in Firefox, on the Mockups page of a private server."""
from __future__ import annotations

import shutil
import subprocess
import unittest
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import cast

from scripts.lib import conf
from scripts.lint.memory_test_support import write_config_fixture
from scripts.review_links import images
from scripts.review_links.browser_test_support import MarionetteFirefox, shared_firefox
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
const saved = root => root.querySelectorAll('[data-paste-image-name] img');
async function openCrop() {
 one('[data-images] a[data-image-zoom]').click();
 await one('[data-image-zoom-frame] img').decode();
 await whenImage(() => !tool('crop').disabled);
 tool('crop').click();
}
"""

type Box = tuple[float, float, float, float]


@unittest.skipUnless(shutil.which("firefox"), "Firefox is required for image cropping")
class ImageCropTests(ImagesServerFixture):
    @contextmanager
    def crop_page(self, width: int = 1440, pattern: str = "gradient:#bed7f2-#315c32") -> Generator[MarionetteFirefox]:
        _ = subprocess.run(["magick", "-seed", "1", "-size", f"{WIDTH}x{HEIGHT}", pattern, str(self.shot)],
                           check=True, timeout=30)
        _ = self.register("Crop this image")
        url = f"http://127.0.0.1:{self.port}{images.PAGE_PATH}"
        browser = shared_firefox()
        with browser.single_origin_page(url, width, 1000):
            browser.wait_for_load(url)
            yield browser

    def run_script(self, browser: MarionetteFirefox, body: str) -> object:
        """Run the body of an async function and return its value. A failure returns its text."""
        script = f"const done=arguments[0];{HELPERS}(async()=>{{{body}}})().then(done,error=>done(String(error)));"
        result = cast(dict[str, object], browser.command("WebDriver:ExecuteAsyncScript", {"script": script, "args": []}))
        return result["value"]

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

    def pasted_files(self) -> list[Path]:
        return list((self.temporary / "review-attachments" / "pasted").glob("*"))

    def picture_size(self, picture: Path) -> tuple[int, int]:
        width, height = subprocess.run(["magick", "identify", "-format", "%w %h", str(picture)],
                                       check=True, capture_output=True, text=True, timeout=30).stdout.split()
        return int(width), int(height)

    def test_a_side_a_corner_and_a_move_set_the_picture(self) -> None:
        with self.crop_page() as browser:
            self.assertEqual(self.run_script(browser, """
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
            self.assertEqual(self.run_script(browser, """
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
            _ = self.run_script(browser, "await openCrop();")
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
            self.assertEqual(self.run_script(browser, """
const press = () => document.activeElement.dispatchEvent(
 new KeyboardEvent('keydown', {key:'Escape', bubbles:true, cancelable:true}));
pageBox().value = 'Keep this feedback.';
await openCrop();
const seen = [pane.querySelector('textarea').value];
tool('cancel-crop').click();
seen.push(cropping(), pane.hidden, zoom.open);
tool('crop').click();
press();
seen.push(cropping(), pane.hidden, zoom.open);
press();
seen.push(zoom.open, pageBox().value, document.querySelectorAll('.paste-image-preview').length);
return seen;
"""), ["Keep this feedback.", False, True, True, False, True, True, False, "Keep this feedback.", 0])
            self.assertEqual(self.pasted_files(), [])

    def test_an_image_without_a_feedback_box_has_no_crop_tool(self) -> None:
        with self.crop_page() as browser:
            self.assertEqual(self.run_script(browser, """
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
        _ = write_config_fixture(conf.path("review_links"), f"new_item.max_image_bytes={limit}\n")
        with self.crop_page(pattern="plasma:fractal") as browser:
            self.assertEqual(self.run_script(browser, """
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
            self.assertEqual(self.run_script(browser, """
await openCrop();
const box = one('[data-crop-box]'), before = box.style.cssText;
HTMLCanvasElement.prototype.toBlob = done => done(null);
tool('use-crop').click();
await whenImage(() => one('[data-crop-status]').textContent);
return [one('[data-crop-status]').textContent, cropping(), box.style.cssText === before,
        tool('use-crop').disabled, document.querySelectorAll('.paste-image-preview').length];
"""), ["Your browser cannot make this picture.", True, True, False, 0])

    def test_send_from_the_pane_sends_the_words_and_the_crop_once(self) -> None:
        _ = write_config_fixture(conf.path("review_links"), "undo_seconds=0\n")
        with self.crop_page() as browser:
            identity = cast(str, browser.script("return document.querySelector('[data-image]').dataset.image", []))
            wait_for_delivery = self.watch_deliveries(identity)
            _ = self.run_script(browser, """
await openCrop();
tool('use-crop').click();
await whenImage(() => saved(pane).length);
""")
            self.type_keys(browser, "Larger, please.")
            self.assertEqual(self.run_script(browser, """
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
            self.assertEqual(self.run_script(browser, """
const load = window.fetch, held = Promise.withResolvers();
window.fetch = async (path, options) => {
 if (path === '/console/pasted-image') await held.promise;
 return load(path, options);
};
await openCrop();
tool('use-crop').click();
await whenImage(() => pictures(pane).length);
const before = pageBox();
document.dispatchEvent(new Event('visibilitychange'));
await whenImage(() => !before.isConnected && pageBox());
const seen = [pictures(pane).length, saved(pane).length];
held.resolve();
await whenImage(() => saved(pane).length && saved(pageBox().form).length);
return seen;
"""), [1, 0])
            self.type_keys(browser, "Larger, please.")
            self.assertEqual(self.run_script(browser, """
tool('close').click();
const box = pageBox();
return [box.value.split('\\n')[0], box.textLength, pictures(box.form).length, saved(box.form).length];
"""), ["Larger, please.", len("Larger, please."), 1, 1])

    def test_a_narrow_window_puts_the_crop_in_the_box_of_the_page(self) -> None:
        with self.crop_page(width=800) as browser:
            self.assertEqual(self.run_script(browser, """
await openCrop();
const shown = [pane.hidden, cropping()];
tool('use-crop').click();
await whenImage(() => saved(pageBox().form).length);
return [...shown, pane.hidden, pictures(pageBox().form).length, document.activeElement === tool('crop')];
"""), [True, True, True, 1, True])


if __name__ == "__main__":
    _ = unittest.main()
