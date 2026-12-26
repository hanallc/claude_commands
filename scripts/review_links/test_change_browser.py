"""Test copy buttons in the Review browser."""

import json
import shutil
import unittest

from scripts.production import update_registration
from scripts.review_links import change_browser, change_page, item_links, page_frame, test_change_page
from scripts.review_links.browser_test_support import firefox_probe_results


class MovedChangeTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for this browser test")
    def test_old_change_form_shows_the_saved_item(self) -> None:
        case = test_change_page.ChangePageTests()
        self.addCleanup(case.doCleanups)
        case.set_up_review(changes=1)
        page = change_browser.render(change_page.ReviewBrowser("fixture"), change_page.DeliveryStatus(case.root))
        probe = r"""<script>
(async()=>{
 const failures=[],send=window.fetch.bind(window),studio_url='/console/studio.html#item=keeper%2FL41';
 try{
  window.fetch=async(url,options)=>options?.method==='POST'
   ? Response.json({answer:'Saved',outcome:'saved',studio_url}) : send(url,options);
  const row=document.querySelector('section[data-pending="true"]');
  await save(row,row.querySelector('form'),'works');
  const link=top.document.querySelector('[data-report-receipt] a');
  if(link?.textContent!=='41' || link.parentElement.textContent!=='Saved on List item 41.'
     || new URL(link.href).searchParams.get('at.studio')!==studio_url)
   failures.push(link?.outerHTML || 'The old form has no item link.');
 }catch(error){failures.push(String(error));}
 await send('/results',{method:'POST',body:JSON.stringify(failures)});
})();
</script>"""
        self.assertEqual(firefox_probe_results(page.replace(b'</body>', probe.encode()+b'</body>')), [[]])


class QuestionCodeTests(unittest.TestCase):
    def test_each_choice_has_its_own_fences(self) -> None:
        parts = update_registration.QuestionParts(ask="Which report?", context="", items=[], recommend="",
                                                  choices=["First ```", "Read #2275 and #gpu.", "Last ```"])
        question = update_registration.OutstandingItem(since="2026-11-15T08:00", text=parts["ask"], parts=parts)
        target = item_links.ItemLinkTarget("keeper", 2275, "Check the report", False)
        links = item_links.LinkTargets({2275: target}, frozenset({"gpu"}))
        _, choices = change_browser.question_parts(question, targets=links)
        self.assertRegex(choices, r"<span>Read <a [^>]+>#2275</a> and <a [^>]+>#gpu</a>\.</span>")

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
        sections = "".join(f'<section data-items="{items}">{body}</section>' for body, items in cases)
        probe = r'''
const failures=[],copied=[];
Object.defineProperty(navigator,'clipboard',{value:{writeText:async text=>{copied.push(text);}}});
for(const [index,section] of [...document.querySelectorAll('section')].entries()){
 const items=section.querySelectorAll('ol > li');
 if(items.length!==Number(section.dataset.items)) failures.push('Unexpected item count for case '+index);
 const buttons=section.querySelectorAll('[data-copy-code]');
 if(items.length && [...buttons].some(button=>button.closest('li')!==items[items.length-1]))
  failures.push('Copy button outside the command item for case '+index);
 const start=copied.length;
 for(const button of buttons) button.click();
 if(JSON.stringify(copied.slice(start))!==JSON.stringify(EXPECTED_CODES))
  failures.push('Unexpected clipboard text for case '+index+': '+JSON.stringify(copied.slice(start)));
}
void fetch('/results',{method:'POST',body:JSON.stringify(failures)});
'''.replace("EXPECTED_CODES", json.dumps([first, second]))
        page = f"<!doctype html><meta charset=utf-8>{sections}<script>{page_frame.COPY_SCRIPT}\n{probe}</script>"
        self.assertEqual(firefox_probe_results(page.encode()), [[]])
