"""Candidate enumeration preserves source locations and rule constraints."""

from __future__ import annotations

import unittest
from typing import final, override

from scripts.style import candidate_generators, rules, style_ledger
from scripts.style.ledger_test_support import LedgerTestCase
from scripts.style.style_reader_test_support import listed_sites


@final
class CandidateGeneratorTests(LedgerTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        (self.repo / "src").mkdir()
        self.write("Cargo.toml", '[package]\nname = "sample"\nversion = "0.1.0"\nedition = "2021"\n')

    def sites(self, name: str, block: str) -> tuple[style_ledger.ListedSite, ...]:
        metadata = "tier: B\nfamily: names\ninput_scope: file\n"
        rule = self.rule(name, metadata + block)
        self.write("case", name)
        tip = self.commit(name)
        with self.ledger() as ledger:
            ledger.set_tip(tip)
            return listed_sites(ledger, rule)

    def test_regex_rule_filters_paths_and_lines_and_sorts_sites(self) -> None:
        block = (
            "candidates:\n  kind: regex\n  surface: whole\n"
            + "  pattern: 'unwrap\\('\n  exclude_pattern: 'approved'\n"
            + "  globs: ['*.rs']\n  paths: [src]\n"
            + "  paths_exempt: [src/generated]\n"
        )
        _ = (self.repo / "src" / "z.rs").write_text("fn z() { last.unwrap(); }\n")
        _ = (self.repo / "src" / "lib.rs").write_text(
            "fn run() {\n    first.unwrap();\n    second.unwrap(); // approved\n}\n"
        )
        (self.repo / "src" / "generated").mkdir()
        _ = (self.repo / "src" / "generated" / "bindings.rs").write_text("value.unwrap();\n")
        _ = (self.repo / "src" / "notes.txt").write_text("value.unwrap();\n")
        _ = (self.repo / "outside.rs").write_text("value.unwrap();\n")

        result = self.sites("regex", block)
        self.assertEqual(
            [(site.path, site.line, site.text) for site in result],
            [("src/lib.rs", 2, "first.unwrap();"), ("src/z.rs", 1, "fn z() { last.unwrap(); }")],
        )

    def test_struct_field_rule_limits_structs_and_field_types(self) -> None:
        block = (
            "candidates:\n  kind: struct_fields\n  surface: whole\n  structs: [Settings]\n"
            + "  field_type_pattern: '\\bbool\\b'\n"
        )
        _ = (self.repo / "src" / "lib.rs").write_text(
            "pub struct Settings {\n    pub enabled: bool,\n    count: usize,\n"
            + "    // commented: bool,\n}\n"
            + "struct Other {\n    enabled: bool,\n}\n"
            + "fn check(enabled: bool) {}\n"
        )

        result = self.sites("fields", block)
        self.assertEqual(
            [(site.path, site.line, site.text) for site in result],
            [("src/lib.rs", 2, "struct Settings: field `enabled: bool`")],
        )

    def test_enumeration_returns_all_200_sites(self) -> None:
        _ = (self.repo / "src" / "lib.rs").write_text(
            "".join(f"fn site_{index}() {{ value.unwrap(); }}\n" for index in range(200))
        )
        result = self.sites("all-sites", "candidates:\n  kind: regex\n  surface: whole\n  pattern: 'unwrap\\('\n")

        self.assertEqual(len(result), 200)
        self.assertEqual([site.line for site in result], list(range(1, 201)))
        self.assertEqual({site.path for site in result}, {"src/lib.rs"})
        self.assertEqual(result[-1].text, "fn site_199() { value.unwrap(); }")

    def test_legacy_surface_preserves_enumeration_and_rule_constraints(self) -> None:
        _ = (self.repo / "src" / "lib.rs").write_text(
            "fn run() {\n    first.unwrap();\n    second.unwrap(); // approved\n}\n"
        )
        _ = (self.repo / "outside.rs").write_text("outside.unwrap();\n")
        declarations = (
            ("", "unclassified"),
            ("  surface: whole\n", "whole"),
            ("  surface: partial\n  uncovered: 'other methods'\n", "partial"),
        )
        for declaration, expected_surface in declarations:
            with self.subTest(surface=expected_surface):
                block = (
                    "mechanism: llm\ncandidates:\n  kind: regex\n"
                    + declaration
                    + "  pattern: 'unwrap\\('\n  exclude_pattern: approved\n  paths: [src]\n"
                )
                legacy = self.rule(expected_surface, block)
                listing = block.removeprefix("mechanism: llm\n")
                if not declaration:
                    listing += "  surface: whole\n"
                result = self.sites(f"listed-{expected_surface}", listing)
                spec = next(rule.candidates for rule in rules.load_rules(self.repo)
                            if rule.rule_id == legacy)
                if spec is None:
                    self.fail("The legacy candidates block was not read")
                self.assertEqual(spec.surface, expected_surface)
                self.assertEqual(spec.pattern, r"unwrap\(")
                self.assertEqual(
                    [(site.path, site.line, site.text) for site in result],
                    [("src/lib.rs", 2, "first.unwrap();")],
                )

    def test_a_cfg_test_item_spans_its_body_and_an_item_with_no_body_gives_none(self) -> None:
        text = (
            "#[cfg(test)]\nmod tests {\n    fn f() { assert_eq!(x, 83); }\n}\n"
            + "#[cfg(test)]\nfn helper(x: u8) -> [u8; 2] {\n    assert_eq!(x, 84); [x, x]\n}\n"
            + "#[cfg(test)]\nfn bound<T>(x: T)\nwhere\n    T: Clone,\n    T: Copy,\n{\n    assert_eq!(x, 85);\n}\n"
            + "#[cfg(test)]\nmod more;\n#[cfg(test)]\nuse super::{a, b};\n#[cfg(test)]\nconst LIMIT: u8 = { 86 };\n"
            + "enum Shape {\n    #[cfg(test)]\n    Dot,\n    Box {\n        side: [u8; 87],\n    },\n}\n"
        )
        self.write("src/lib.rs", text)
        sites = self.sites("test-items", "candidates:\n  kind: test_literals\n  surface: whole\n")
        self.assertEqual([site.line for site in sites], [3, 7, 15])

    def test_literal_generators_read_cfg_test_items(self) -> None:
        _ = (self.repo / "src" / "lib.rs").write_text(
            "pub fn run() -> u32 {\n    let base = 42;\n    base\n}\n\n"
            + "#[cfg(test)]\nfn helper(x: u32) -> u32 {\n    assert!(x != 66);\n    x + 77\n}\n\n"
            + "#[cfg(test)]\nmod tests {\n    #[test]\n    fn checks() {\n        assert_eq!(super::helper(1), 78);\n"
            + "    }\n}\n"
        )
        for kind, expected in (("literals", [2]), ("test_literals", [8, 16])):
            with self.subTest(kind=kind):
                sites = self.sites(kind, f"candidates:\n  kind: {kind}\n  surface: whole\n")
                self.assertEqual([site.line for site in sites], expected)


class AllowScopeTests(unittest.TestCase):
    def test_an_allow_scope_is_the_item_body_after_a_const_block_in_its_signature(self) -> None:
        body = " {\n    value.unwrap()\n}\n"
        for signature in ("fn f() -> S<{ N }>", "fn f<const N: usize>(a: [u8; { N }])",
                          "fn f<T>() where T: Tr<{ N }>", "impl<T: Into<u8>> Tr for S<{ N }> where T: Fn() -> u8"):
            with self.subTest(signature=signature):
                masked = candidate_generators.mask_source("#[allow(clippy::unwrap_used)]\n" + signature + body)
                self.assertEqual(candidate_generators.boilerplate_allows(masked),
                                 (candidate_generators.BoilerplateAllow(line=1, column=0, stale=(), local=True),))
        arm = ("match shape {\n    #[allow(clippy::unwrap_used)]\n    Shape::Box { side }{guard} => {\n"
               + "        side.unwrap()\n    }\n}\n")
        for guard in ("", " if side.is_some()", " | Shape::Line { side }"):
            with self.subTest(guard=guard):
                allows = candidate_generators.boilerplate_allows(candidate_generators.mask_source(
                    arm.replace("{guard}", guard)))
                self.assertEqual([(allow.stale, allow.local) for allow in allows], [((), False)])
        for item in ("mod tests", "fn f(a: u8) -> u8"):
            with self.subTest(item=item):
                masked = candidate_generators.mask_source(
                    "#[allow(clippy::unwrap_used, clippy::panic)]\n" + item + body + "fn g() { panic!() }\n")
                self.assertEqual(
                    candidate_generators.boilerplate_allows(masked),
                    (candidate_generators.BoilerplateAllow(line=1, column=0, stale=("clippy::panic",), local=True),))

    def test_an_allow_scope_is_the_whole_item_after_the_attribute(self) -> None:
        length = "fn length(value: Option<usize>) -> usize { value.unwrap() } 1"
        for item, local in (
            ("#[cfg(test)] #[allow(clippy::unwrap_used)] fn f() -> [u8; { " + length + " }] { [0] }\n", True),
            ("#[allow(clippy::unwrap_used)]\nfn f() -> [u8; {\n    " + length + "\n}] {\n    [0]\n}\n", True),
            ("#[allow(clippy::unwrap_used)]\nstruct S<const N: usize = { Some(3).unwrap() }> {\n    a: [u8; N],\n}\n",
             True),
            ("#[allow(clippy::unwrap_used)]\nfn f<T>()\nwhere\n    T: Tr<{ Some(3).unwrap() }>,\n    T: Copy,\n{\n}\n",
             True),
            ("#[allow(clippy::unwrap_used)]\n#[doc = include_str!(\"a.md\")]\n"
             + "fn f() -> [u8; {\n    mod x;\n    1\n}] {\n    Some([0]).unwrap()\n}\n", False),
        ):
            with self.subTest(item=item):
                allows = candidate_generators.boilerplate_allows(candidate_generators.mask_source(item))
                self.assertEqual([(allow.stale, allow.local) for allow in allows], [((), local)])

    def test_an_include_word_or_a_macro_item_in_the_file_makes_no_scope_local(self) -> None:
        scope = "#[allow(clippy::unwrap_used)]\nmod tests {\n    fn f() {\n        {call}\n    }\n}\n"
        for head, call, local in (
            ("use std::include as load;\n", 'load!("helpers.rs");', False),
            ("use std::include;\n", "", False),
            ("", 'std::r#include!("helpers.rs");', False),
            ("macro_rules! open {\n    ($x:expr) => { $x.unwrap() };\n}\n", "open!(value);", False),
            ("", 'let _ = include_str!("helpers.rs");', True),
        ):
            with self.subTest(head=head, call=call):
                masked = candidate_generators.mask_source(head + scope.replace("{call}", call))
                self.assertEqual([allow.local for allow in candidate_generators.boilerplate_allows(masked)], [local])


if __name__ == "__main__":
    _ = unittest.main()
