"""Check the words of the List with a private configuration folder."""
from __future__ import annotations

import io
import os
import re
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from scripts.lib import conf
from scripts.production import list_records, workflow


def repository_text() -> str:
    return (conf.repository_root() / "config/workflow.conf").read_text(encoding="utf-8")


def with_words(text: str, words: dict[str, str]) -> str:
    """Set each shown word. The saved word can have any value."""
    for name, word in words.items():
        text, count = re.subn(rf"(?m)^{re.escape(name)}\.shown=.*$", f"{name}.shown={word}", text)
        if count != 1:
            raise AssertionError(f"{name} has {count} shown words.")
    return text


class WorkflowTests(unittest.TestCase):
    def test_file_and_code_have_the_same_names(self) -> None:
        text = repository_text()
        with patch.dict(os.environ, CONF_DIR=str(conf.repository_root() / "config")):
            with redirect_stderr(io.StringIO()) as warnings:
                _ = workflow.read()
        self.assertEqual(warnings.getvalue(), "")
        for section, members in (("states", list_records.ItemState), ("marks", list_records.ItemMark),
                                 ("types", list_records.ItemType)):
            with self.subTest(section=section):
                names = {member.name.lower() for member in members}
                saved = set(re.findall(rf"(?m)^{section}\.(\w+)\.", text))
                old = set(re.findall(rf"(?m)^{section}\.(\w+)\.old=yes$", text))
                self.assertEqual(names - saved, set(), "The file has no entry for these members.")
                self.assertEqual(saved - old - names, set(), "The code has no member for these entries.")

    def test_word_changes_with_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, CONF_DIR=folder):
            path = conf.path("workflow")
            text = with_words(repository_text(), {"states.scheduled": "Scheduled", "types.scheduled": "Scheduled",
                                                  "marks.needs_me": "Needs me", "types.bug": "Bug"})
            _ = path.write_text(text, encoding="utf-8")
            first = workflow.read()
            changed = with_words(text, {"states.scheduled": "Later", "marks.needs_me": "My turn", "types.bug": "Defect"})
            _ = path.write_text(changed, encoding="utf-8")
            second = workflow.read()
            self.assertEqual(first.shown("states", "scheduled"), "Scheduled")
            self.assertEqual(second.shown("states", "scheduled"), "Later")
            self.assertEqual(second.shown("types", "scheduled"), "Scheduled")
            self.assertEqual(second.word(list_records.ItemState.SCHEDULED), "Later")
            self.assertEqual(second.word(list_records.ItemType.SCHEDULED), "Scheduled")
            self.assertEqual(first.shown("marks", "needs_me"), "Needs me")
            self.assertEqual(second.shown("marks", "needs_me"), "My turn")
            self.assertEqual(first.shown("types", "bug"), "Bug")
            self.assertEqual(second.shown("types", "bug"), "Defect")

    def test_recovery(self) -> None:
        saved = re.search(r"(?m)^types\.bug\.shown=(.+)$", repository_text())
        new = re.search(r"(?m)^states\.new\.shown=(.+)$", repository_text())
        assert saved is not None and new is not None
        text = with_words(repository_text(), {"states.new": "Fresh"})
        for case, contents in (
            ("missing file", ""),
            ("blank word", text.replace(saved[0], "types.bug.shown=")),
            ("missing key", text.replace(saved[0], "")),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, CONF_DIR=folder):
                if contents:
                    _ = conf.path("workflow").write_text(contents, encoding="utf-8")
                with redirect_stderr(io.StringIO()) as warnings:
                    definition = workflow.read()
                self.assertEqual(warnings.getvalue().count("warning:"), 1)
                self.assertIn("types.bug.shown" if contents else "workflow.conf", warnings.getvalue())
                self.assertEqual(definition.shown("types", "bug"), saved[1])
                self.assertEqual(definition.shown("states", "new"), "Fresh" if contents else new[1])
