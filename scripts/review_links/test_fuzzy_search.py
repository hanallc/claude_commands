"""Check the fuzzy filter rule of the Studio and Review pages (List 817)."""

import json
import shutil
import unittest

from scripts.review_links import fuzzy_search
from scripts.review_links.browser_test_support import firefox_probe_results

TEXTS = ("bug: a new camera shows no cable", "hana", "waiting for nate", "523", "item 12345")
CASES = (
    ("", True), ("camera", True), ("new camera", True), ("camra", True), ("cmaera", True), ("camr", True),
    ("hana camra", True), ("cabel", True), ("waitng for nate", True), ("523", True),
    ("524", False), ("bog", False), ("zebra", False), ("camra zebra", False), ("cmra", False), ("- -", False),
    ("smiling", False), ("photographs", False), ("😀", False), ("camera \u1c8a", False), ("12345", True), ("12346", False), ("item 12354", False),
)


class FuzzySearchTests(unittest.TestCase):
    def test_each_typed_word_may_be_near_a_word_of_the_row(self) -> None:
        for words, expected in CASES:
            with self.subTest(words=words):
                self.assertEqual(fuzzy_search.matches(words, TEXTS), expected)

    def test_the_error_allowance_grows_with_the_word(self) -> None:
        self.assertEqual([fuzzy_search.allowed_errors("x" * size) for size in (1, 3, 4, 7, 8, 12)], [0, 0, 1, 1, 2, 2])
        self.assertEqual(fuzzy_search.allowed_errors("12345678"), 0)
        self.assertEqual(fuzzy_search.edit_distance("camra", "camera", 1), 1)
        self.assertEqual(fuzzy_search.edit_distance("cmaera", "camera", 1), 1)
        self.assertEqual(fuzzy_search.edit_distance("abcdef", "uvwxyz", 2), 3)

    @unittest.skipUnless(shutil.which("firefox"), "Firefox is required for browser checks")
    def test_the_page_script_gives_the_server_answer(self) -> None:
        expected = [[words, fuzzy_search.matches(words, TEXTS)] for words, _ in CASES]
        probe = ('<script>' + fuzzy_search.SCRIPT + '(async()=>{const texts=TEXTS,expected=EXPECTED,failures=[];'
                 + 'for(const [words,match] of expected) if(fuzzyMatches(words,texts)!==match)'
                 + ' failures.push(words+" gives "+!match);'
                 + "await fetch('/results',{method:'POST',body:JSON.stringify(failures)});})();</script>")
        probe = probe.replace("TEXTS", json.dumps(TEXTS)).replace("EXPECTED", json.dumps(expected))
        self.assertEqual(firefox_probe_results(probe.encode()), [[]])


if __name__ == "__main__":
    _ = unittest.main()
