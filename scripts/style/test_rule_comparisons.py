"""The ticket reader gives the stated catalog, metadata, history and rule edits for fixture rule files."""

from __future__ import annotations

import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import cast, final, override
from unittest import mock

from scripts.style.ledger_test_support import LedgerTestCase
from scripts.style.style_reader_test_support import identity_at, same_judgment
from scripts.style import style_admin, style_ledger
from scripts.style import _rule_request, rules, style_reader, style_rules
from scripts.style.candidate_generators import CandidatesSpec


def metadata(path: Path) -> dict[str, object]:
    return style_rules._metadata(path)  # pyright: ignore[reportPrivateUsage]


@final
class RuleComparisons(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _ = self.enterContext(mock.patch.object(_rule_request, "_history_reader", None))
        _ = self.enterContext(mock.patch.object(_rule_request, "_history_lifetime", self.enterContext(contextlib.ExitStack())))

    def test_real_global_catalog(self) -> None:
        if not style_rules.NATE_STYLE_DIR.is_dir():
            self.skipTest(f"Missing rule folder {style_rules.NATE_STYLE_DIR}")
        self.assertTrue(rules.load_rules(None))

    def test_catalog_with_member_glob(self) -> None:
        global_root = self.root / "global"
        _ = self.enterContext(mock.patch.object(style_rules, "NATE_STYLE_DIR", global_root))
        (global_root / "rust").mkdir(parents=True)
        _ = (global_root / "rust/plain.md").write_text("# Plain\n")
        _ = (self.root / "Cargo.toml").write_text('[workspace]\nmembers=["lib/*"]\nexclude=["lib/ignored"]\n')
        for name in ("ignored", "member"):
            folder = self.root / "lib" / name
            folder.mkdir(parents=True)
            _ = (folder / "Cargo.toml").write_text(f'[package]\nname="{name}"\n')
        for directory in ("style", "member/style"):
            folder = self.root / "docs" / directory
            folder.mkdir(parents=True)
            _ = (folder / "names.md").write_text(
                "---\ntier: 'B'\nfamily: names\napproval: always\nmode: propose\npre_filter: hello\n"
                + "candidates:\n  kind: regex\n  surface: partial\n  uncovered: other\n  globs: [a, b]\n"
                + "  pattern: 'one''s'\n---\n# Body\n")
        catalog = rules.load_rules(self.root)
        self.assertEqual([(rule.rule_id, rule.reach) for rule in catalog],
                         [("global:rust/plain.md", rules.RepoReach()), ("local:docs/style/names.md", rules.RepoReach()),
                          ("local:docs/member/style/names.md", rules.MemberReach("member", Path("lib/member")))])
        self.assertEqual([rule.input_scope for rule in catalog], ["crate"] * 3)
        plain, *local = catalog
        self.assertEqual((plain.tier, plain.family, plain.mode_propose, plain.approval, plain.pre_filter, plain.candidates),
                         ("unclassified", None, False, rules.UserApproves(), None, None))
        for rule in local:
            self.assertEqual((rule.tier, rule.family, rule.mode_propose, rule.approval, rule.pre_filter),
                             ("B", "names", True, rules.AlwaysApproved("names"), "hello"))
            assert isinstance(rule.candidates, CandidatesSpec)
            self.assertEqual((rule.candidates.kind, rule.candidates.surface, rule.candidates.uncovered,
                              rule.candidates.globs, rule.candidates.pattern),
                             ("regex", "partial", "other", ("a", "b"), "one's"))
        ignored = self.root / "docs/ignored/style"
        ignored.mkdir(parents=True)
        _ = (ignored / "rule.md").write_text("# Rule\n")
        self.assert_invalid(f"{ignored / 'rule.md'}: member-local rule names no workspace member ignored")

    def assert_invalid(self, message: str) -> None:
        with self.assertRaises(rules.RuleValidationError) as error:
            _ = rules.load_rules(self.root)
        self.assertEqual(str(error.exception), message)

    def test_invalid_rules(self) -> None:
        _ = self.enterContext(mock.patch.object(style_rules, "NATE_STYLE_DIR", self.root))
        directory = self.root / "docs/style"
        directory.mkdir(parents=True)
        path = directory / "example.md"
        for metadata, reason in (("tier: B", "family is required for tier B, C and D"),
                                 ("tier: invalid", "tier must be A, B, C, D or E"),
                                 ("tier: B\ntier: C", f"{path}:3: duplicate frontmatter key: tier")):
            with self.subTest(metadata=metadata):
                _ = path.write_text(f"---\n{metadata}\n---\n")
                self.assert_invalid(f"{path}: {reason}")

    def test_units_and_focus(self) -> None:
        folder = self.root / "docs/style"
        folder.mkdir(parents=True)
        first = folder / "first.md"
        second = folder / "second.md"
        _ = second.write_text("No heading\n")
        _ = self.enterContext(mock.patch.object(style_rules, "list_style_files", return_value=[first, second]))
        listed = ["non-negotiable", "a, b"]
        for tags, parsed, cost in (("tags: [non-negotiable, 'a, b']", listed, 0),
                                   ("tags:\n  - non-negotiable\n  - 'a, b'", listed, 0), ("tags: plain", "plain", 1)):
            _ = first.write_text(
                f"---\n{tags}\nsee_also: ['[[second]]', \"[[second]]\", '[[missing]]']\n"
                + "pre_filter: 'one''s'\ncandidates:\n  kind: regex\n  paths: [one, two]\n---\n## First\n")
            with self.subTest(tags=tags):
                self.assertEqual(style_rules.parse_frontmatter(first).fields, {
                    "tags": parsed, "see_also": ["[[second]]", "[[second]]", "[[missing]]"], "pre_filter": "one's",
                    "candidates": {"kind": "regex", "paths": ["one", "two"]}})
                self.assertEqual((metadata(first)["title"], metadata(first)["pre_filter"]), ("First", "one's"))
                self.assertEqual(
                    style_rules.focused_units(self.root, ["first", "first.md", "docs/style/first.md", str(second)]),
                    [style_rules.Unit("docs/style/first.md", cost, 1, "First", ("docs/style/first.md",),
                                      ("docs/style/second.md",), "one's"),
                     style_rules.Unit("docs/style/second.md", 1, 2, "second.md", ("docs/style/second.md",), ())])
                with self.assertRaisesRegex(SystemExit, "Could not resolve guideline: missing"):
                    _ = style_rules.resolve_focus_targets(["missing"], self.root)

    def history_fixture(self) -> tuple[rules.Rule, list[str]]:
        _ = self.enterContext(mock.patch.object(style_rules, "NATE_STYLE_DIR", self.root))
        _ = subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        path = self.root / "rust/names.md"
        path.parent.mkdir()
        pins: list[str] = []
        for extra in ("", "tags: [one]\n", "input_scope: file\n"):
            content = f"---\ntier: C\nfamily: names\n{extra}---\n# Old\n"
            pins.append(subprocess.run(["git", "-C", str(self.root), "hash-object", "-w", "--stdin"],
                                       text=True, input=content, capture_output=True, check=True).stdout.strip())
        _ = path.write_text("---\ntier: C\nfamily: names\n---\n# New\n")
        current, = rules.load_rules(None)
        return current, pins

    def test_history_reader_restarts_after_exit(self) -> None:
        current, pins = self.history_fixture()
        identity = identity_at(pins[0], current)
        self.assertTrue(identity)
        reader = cast(subprocess.Popen[str], getattr(_rule_request, "_history_reader"))
        assert reader.stdin is not None
        reader.stdin.close()
        self.assertEqual(reader.wait(), 0)
        self.assertEqual(identity_at(pins[1], current), identity)
        self.assertIsNot(cast(object, getattr(_rule_request, "_history_reader")), reader)

    def test_known_pins_share_one_request(self) -> None:
        current, pins = self.history_fixture()
        with (mock.patch.object(_rule_request, "read", wraps=_rule_request.read) as requests):
            result = rules.historical_identities(set(pins), current)
            self.assertEqual(requests.call_count, 1)
        self.assertEqual(result, {pin: identity_at(pin, current) for pin in pins})
        self.assertTrue(all(result.values()))
        self.assertEqual(result[pins[0]], result[pins[1]])
        self.assertNotEqual(result[pins[0]], result[pins[2]])

    def test_history_process_count(self) -> None:
        current, pins = self.history_fixture()
        with (mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as starts):
            self.assertTrue(same_judgment(current.blob, current))
            self.assertEqual(identity_at(current.blob, current), current.judgment_identity)
            self.assertEqual(starts.call_count, 0)
            for _ in range(50):
                self.assertTrue(same_judgment(pins[0], current, compared_blob=pins[1]))
                self.assertTrue(identity_at(pins[1], current))
            self.assertLessEqual(starts.call_count, 2)
            self.assertGreater(starts.call_count, 0)
            _ = (self.root / ".git").rename(self.root / "previous")
        _ = subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.assertFalse(same_judgment(pins[0], current, compared_blob=pins[1]))

    def test_distinct_historical_pins_share_validation_across_reads(self) -> None:
        current, pins = self.history_fixture()
        for index in range(50 - len(pins)):
            content = f"---\ntier: C\nfamily: names\ntags: [tag{index}]\n---\n# Old\n"
            pins.append(subprocess.run(["git", "-C", str(self.root), "hash-object", "-w", "--stdin"],
                                       text=True, input=content, capture_output=True, check=True).stdout.strip())
        with mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as starts:
            expected = [identity_at(pin, current) for pin in pins]
            self.assertTrue(all(expected))
            for _ in range(2):
                self.assertEqual([identity_at(pin, current) for pin in pins], expected,
                                 "a repeated read gives the same identities from the same process")
            self.assertEqual(len(set(pins)), 50)
            self.assertEqual(starts.call_count, 1)

    def test_history(self) -> None:
        current, pins = self.history_fixture()
        self.assertEqual([same_judgment(pins[0], current, compared_blob=pin) for pin in [*pins, current.blob, "invalid"]],
                         [True, True, False, False, False])

    def test_malformed_quotes(self) -> None:
        path = self.root / "quoted.md"
        for value, reason in (
                (r'"🦀\u00"', r"Invalid \uXXXX escape: line 1 column 4 (char 3)"),
                (r'"λ\uXY12"', r"Invalid \uXXXX escape: line 1 column 4 (char 3)"),
                (r'"中\x"', r"Invalid \escape: line 1 column 3 (char 2)"),
                ("'unclosed", "unclosed frontmatter quote"),
                ('"unclosed', "unclosed frontmatter quote"),
                ("'closed' tail", "unexpected text after frontmatter quote"),
                (r'"é\q"', r"Invalid \escape: line 1 column 3 (char 2)"),
                (r'"bad\u12z4"', r"Invalid \uXXXX escape: line 1 column 6 (char 5)"),
                ('"raw\ttab"', "Invalid control character at: line 1 column 5 (char 4)"),
                ("['one', 'two]", "unclosed frontmatter quote"),
                ('["bad" tail]', "unterminated frontmatter inline list"),
                ('"trailing\\"', "unclosed frontmatter quote")):
            with self.subTest(value=value):
                _ = path.write_text(f"---\npre_filter: {value}\n---\n")
                with self.assertRaises(ValueError) as error:
                    _ = style_rules.parse_frontmatter(path)
                self.assertEqual(str(error.exception), f"{path}:2: {reason}")

    def test_catalog_supplies_all_rule_metadata_in_one_request(self) -> None:
        _ = self.enterContext(mock.patch.object(style_rules, "NATE_STYLE_DIR", self.root))
        folder = self.root / "rust"
        folder.mkdir()
        for tool in ("clippy", "rustfmt", "mend"):
            _ = (folder / f"{tool}.md").write_bytes(
                f"---\r\ntier: A\r\nmechanism: {tool}\r\npre_filter: {tool}\r\n---\r\n# {tool}\r\n".encode())
        _ = style_reader.reader_binary(use="ticket")  # Check the program before the count starts.
        with (mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as starts):
            catalog = rules.load_rules(None)
            self.assertEqual(len(catalog), 3)
            for rule in catalog:
                self.assertEqual(style_rules.parse_frontmatter(rule.path)["mechanism"], [rule.name])
                self.assertEqual(metadata(rule.path)["title"], rule.name)
                self.assertEqual(rule.pre_filter, rule.name)
            self.assertEqual(starts.call_count, 1)
            changed = catalog[0].path
            _ = changed.write_text("---\npre_filter: [invalid]\n---\n# Edited\n")
            self.assertEqual(metadata(changed)["title"], "Edited")
            self.assertEqual(style_rules.parse_frontmatter(changed)["pre_filter"], ["invalid"])
            self.assertIn("pre_filter must be a scalar", str(metadata(changed)["invalid_filter"]))
            self.assertEqual(starts.call_count, 2)


@final
class RuleAdminComparisons(LedgerTestCase):
    def change_rules(self, *, delete: bool = False, conflict: bool = False) -> tuple[str, dict[str, str]]:
        """Run one rule edit two times in a fixture folder. Return its output and the files after the edit."""
        root = self.rule_dir.parent if delete else self.root / "rules"
        directory = root / "rust"
        history = root / ".history"
        directory.mkdir(parents=True, exist_ok=True)
        history.mkdir(exist_ok=True)
        if not delete:
            _ = (directory / "old.md").write_text("[[old]]\n")
        _ = (directory / "related.md").write_text(self.RELATED)
        if conflict:
            _ = (directory / "new.md").write_text("original")
        _ = (history / "run.jsonl").write_text(self.HISTORY)

        def files() -> dict[str, str]:
            return {str(path.relative_to(root)): path.read_text() for path in root.rglob("*") if path.is_file()}

        out = io.StringIO()
        with (mock.patch.object(style_admin, "NATE_STYLE_DIR", root),
              mock.patch.object(style_admin, "RUST_STYLE_DIR", directory),
              mock.patch.object(style_admin, "HISTORY_DIR", history),
              contextlib.redirect_stdout(out)):
            if conflict:
                with self.assertRaises(SystemExit) as error:
                    style_admin.run_rename("old", "new")
                self.assertEqual(str(error.exception), "Target style file already exists: new.md")
                return out.getvalue(), files()

            def change() -> None:
                if delete:
                    style_admin.run_delete("old")
                else:
                    style_admin.run_rename("old", "new")

            change()
            changed = files()
            change()
        self.assertEqual(files(), changed, "a repeat of the same edit writes nothing")
        return out.getvalue(), changed

    RELATED: str = '---\nsee_also:\n  - "[[old|near]]"\n  - "[[other]]"\n---\n[[old]] [[old|alias]]\n'
    HISTORY: str = ('{"reviewed_units":[{"guideline_id":"rust/old.md"}]}\n'
                    + '{"reviewed_units":[{"guideline_id":"rust/other.md"},{"guideline_id":"rust/old.md"}]}\n')

    def test_rename_links(self) -> None:
        output, files = self.change_rules()
        self.assertEqual(output, "".join(
            f"Renamed: old.md -> new.md\n.history files updated: {history}\n.history entries updated: {entries}\n"
            + f"Obsidian files updated: {links} (covers see_also frontmatter)\n"
            for history, entries, links in ((1, 2, 2), (0, 0, 0))))
        self.assertEqual(files, {
            "rust/new.md": "[[new]]\n",
            "rust/related.md": '---\nsee_also:\n  - "[[new|near]]"\n  - "[[other]]"\n---\n[[new]] [[new|alias]]\n',
            ".history/run.jsonl": '{"reviewed_units": [{"guideline_id": "rust/new.md"}]}\n'
                                  + '{"reviewed_units": [{"guideline_id": "rust/other.md"}, {"guideline_id": "rust/new.md"}]}\n'})

    def test_existing_target(self) -> None:
        self.assertEqual(self.change_rules(conflict=True), ("", {
            "rust/old.md": "[[old]]\n", "rust/new.md": "original", "rust/related.md": self.RELATED,
            ".history/run.jsonl": self.HISTORY}))

    def test_delete_with_open_finding(self) -> None:
        rule = self.rule("old")
        ledger = self.ledger()
        finding = ledger.hold(rule, self.sources[0], 1, "fn old() {}", "rename", "old", "new", self.blob(rule), "36001")
        output, files = self.change_rules(delete=True)
        self.assertEqual(output, "".join(
            f"Deleted: old.md\n.history files updated: {history}\n.history entries removed: {entries}\n"
            + f"Run records removed: {runs}\nsee_also frontmatter cleaned: {links} file(s), {links} reference(s)\n"
            + f"Obsidian files updated: {links}\n"
            for history, entries, runs, links in ((1, 2, 1, 1), (0, 0, 0, 0))))
        self.assertEqual(files, {
            "rust/related.md": '---\nsee_also:\n  - "[[other]]"\n---\nold alias\n',
            ".history/run.jsonl": '{"reviewed_units": [{"guideline_id": "rust/other.md"}]}\n'})
        self.assertIn(finding, ledger.held_findings(style_ledger.AllHeldFindings()))
