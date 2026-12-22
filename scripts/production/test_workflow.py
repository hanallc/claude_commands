"""Check the words of the List with a private configuration folder."""
from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from scripts.lib import conf
from scripts.production import list_records, workflow


def repository_text() -> str:
    return (conf.repository_root() / "config/workflow.conf").read_text(encoding="utf-8")


class WorkflowTests(unittest.TestCase):
    def test_saved_words(self) -> None:
        with patch.dict(os.environ, CONF_DIR=str(conf.repository_root() / "config")):
            with redirect_stderr(io.StringIO()) as warnings:
                definition = workflow.read()
        self.assertEqual(warnings.getvalue(), "")
        for state in list_records.ItemState:
            self.assertEqual(definition.shown("states", state.name.lower()), state.value)
        for mark in list_records.ItemMark:
            self.assertEqual(definition.shown("marks", mark.name.lower()), mark.value)
        for kind in list_records.ItemType:
            self.assertEqual(definition.shown("types", kind.name.lower()), kind.value)

    def test_word_changes_with_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, CONF_DIR=folder):
            path = conf.path("workflow")
            text = repository_text()
            _ = path.write_text(text, encoding="utf-8")
            first = workflow.read()
            changed = text.replace("states.scheduled.shown=Scheduled", "states.scheduled.shown=Later")
            changed = changed.replace("marks.needs_me.shown=Needs me", "marks.needs_me.shown=My turn")
            changed = changed.replace("types.bug.shown=Bug", "types.bug.shown=Defect")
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
        text = repository_text().replace("states.new.shown=New", "states.new.shown=Fresh")
        for case, contents in (
            ("missing file", ""),
            ("blank word", text.replace("types.bug.shown=Bug", "types.bug.shown=")),
            ("missing key", text.replace("types.bug.shown=Bug", "")),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, CONF_DIR=folder):
                if contents:
                    _ = conf.path("workflow").write_text(contents, encoding="utf-8")
                with redirect_stderr(io.StringIO()) as warnings:
                    definition = workflow.read()
                self.assertEqual(warnings.getvalue().count("warning:"), 1)
                self.assertIn("types.bug.shown" if contents else "workflow.conf", warnings.getvalue())
                self.assertEqual(definition.shown("types", "bug"), "Bug")
                self.assertEqual(definition.shown("states", "new"), "Fresh" if contents else "New")
