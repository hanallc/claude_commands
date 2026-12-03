"""Test copy buttons in the Review browser."""

import json
import shutil
import unittest

from scripts.review_links import change_browser, change_page, list_page, page_frame, review_page
from scripts.review_links.browser_test_support import firefox_probe_results


class QuestionCodeTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for this browser test")
    def test_adjacent_code_blocks_stay_in_one_numbered_item(self) -> None:
        self.check_adjacent_code_blocks("\r\n")

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for this browser test")
    def test_adjacent_lf_code_blocks_stay_in_one_numbered_item(self) -> None:
        self.check_adjacent_code_blocks("\n")

    def check_adjacent_code_blocks(self, newline: str) -> None:
        first = 'printf "<tag> & value"'
        second = "Choices: 3. This is code.\n\nRecommended: Keep this line."
        first_fence = newline.join(("```sh", first, "```"))
        second_fence = newline.join(("```text", *second.splitlines(), "```"))
        blank = newline * 2
        adjacent = first_fence + newline + second_fence
        numbered = newline.join(("1. Read the title.", "2. Run both:", "", ""))
        inline, choices = change_browser.text_sections(numbered + adjacent + blank + "Read the result.")
        spaced, spaced_choices = change_browser.text_sections(numbered + first_fence + blank + second_fence)
        self.assertEqual(choices, "")
        self.assertEqual(spaced_choices, "")
        self.assertTrue(inline.endswith("<p>Read the result.</p>"))

        cases = (
            (change_browser.item_list(["Run both:", adjacent]), 1),
            (change_browser.item_list(["Run both:" + newline + adjacent]), 1),
            (change_browser.item_list(["Run both:", first_fence, second_fence]), 1),
            (inline, 2),
            (spaced, 2),
            (change_page.review_html(adjacent), 0),
            (change_browser.question_paragraphs(adjacent), 0),
        )
        image_name = "a" * 20 + ".png"
        image_path = "/srv/attachments/pasted/" + image_name
        link = "https://example.test/layout"
        words = newline.join((f"See {link}", "", adjacent, "", f"Image: {image_path}"))
        pasted = (
            ("Review question", review_page.section("Question", words)),
            ("Review answer", review_page.answer_section(words)),
            ("Studio log", list_page.item_text_html(words, paragraphs=True)),
        )
        for page, body in pasted:
            with self.subTest(page=page):
                self.assertNotIn(image_path, body)
                self.assertIn(f'href="/console/pasted-image?name={image_name}"', body)
                self.assertIn(f'href="{link}"', body)
        cases += tuple((body, 0) for _, body in pasted)
        code_path = "/srv/attachments/pasted/" + "b" * 20 + ".png"
        fenced_line = f"Image: {code_path}"
        mixed = newline.join((f"Image: {image_path}", "```text", fenced_line, "```"))
        sections = "".join(f'<section data-items="{items}">{body}</section>' for body, items in cases)
        sections += ('<section data-items="0" data-fenced-image>'
                     + change_browser.question_paragraphs(mixed) + "</section>")
        prose_line = "Example: " + fenced_line
        prose = newline.join((prose_line, f"Image: {image_path}"))
        sections += ('<section data-items="0" data-prose-image>' + change_browser.question_paragraphs(prose) + "</section>")
        probe = r'''
const failures=[],copied=[];
Object.defineProperty(navigator,'clipboard',{value:{writeText:async text=>{copied.push(text);}}});
for(const [index,section] of [...document.querySelectorAll('section[data-items]')].entries()){
 const items=section.querySelectorAll('ol > li');
 if(items.length!==Number(section.dataset.items)) failures.push('Unexpected item count for case '+index);
 const buttons=section.querySelectorAll('[data-copy-code]');
 if(items.length && [...buttons].some(button=>button.closest('li')!==items[items.length-1]))
  failures.push('Copy button outside the command item for case '+index);
 const start=copied.length;
 for(const button of buttons) button.click();
 const expected=section.hasAttribute('data-fenced-image') ? [FENCED_LINE] :
  section.hasAttribute('data-prose-image') ? [] : EXPECTED_CODES;
 if(JSON.stringify(copied.slice(start))!==JSON.stringify(expected))
  failures.push('Unexpected clipboard text for case '+index+': '+JSON.stringify(copied.slice(start)));
 if(section.hasAttribute('data-fenced-image')){
  const previews=[...section.querySelectorAll('.paste-image-preview img')].map(image=>image.getAttribute('src'));
  if(JSON.stringify(previews)!==JSON.stringify([ATTACHMENT_URL])) failures.push('The code line became a preview.');
 }
 if(section.hasAttribute('data-prose-image')){
  const previews=[...section.querySelectorAll('.paste-image-preview img')].map(image=>image.getAttribute('src'));
  if(!section.textContent.includes(PROSE_LINE) || JSON.stringify(previews)!==JSON.stringify([ATTACHMENT_URL]))
   failures.push('The literal example became an image preview: '+JSON.stringify(previews));
 }
}
void fetch('/results',{method:'POST',body:JSON.stringify(failures)});
'''.replace("EXPECTED_CODES", json.dumps([first, second])).replace("FENCED_LINE", json.dumps(fenced_line)).replace(
            "PROSE_LINE", json.dumps(prose_line)).replace(
            "ATTACHMENT_URL", json.dumps(f"/console/pasted-image?name={image_name}"))
        page = f"<!doctype html><meta charset=utf-8>{sections}<script>{page_frame.COPY_SCRIPT}\n{probe}</script>"
        self.assertEqual(firefox_probe_results(page.encode()), [[]])
