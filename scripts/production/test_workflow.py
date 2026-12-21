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
            definition = workflow.read()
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
            self.assertEqual(workflow.read().shown("states", "scheduled"), "Scheduled")
            _ = path.write_text(text.replace("scheduled.shown=Scheduled", "scheduled.shown=Later", 1), encoding="utf-8")
            self.assertEqual(workflow.read().shown("states", "scheduled"), "Later")
            self.assertEqual(workflow.read().shown("types", "scheduled"), "Scheduled")

    def test_invalid_file_warns_once_and_uses_repository_words(self) -> None:
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, CONF_DIR=folder):
            text = repository_text().replace("new.shown=New", "new.shown=Fresh").replace("bug.shown=Bug", "bug.shown=")
            _ = conf.path("workflow").write_text(text, encoding="utf-8")
            with redirect_stderr(io.StringIO()) as warnings:
                self.assertEqual(workflow.read().shown("states", "new"), "New")
                self.assertEqual(workflow.read().shown("types", "bug"), "Bug")
            self.assertEqual(warnings.getvalue().count("warning:"), 1)
            self.assertIn("bug.shown", warnings.getvalue())

    def test_missing_word(self) -> None:
        with self.assertRaisesRegex(ValueError, r"needs new\.shown"):
            _ = workflow.parse(repository_text().replace("new.shown=New", ""))

    def test_duplicate_word(self) -> None:
        with self.assertRaisesRegex(ValueError, "repeats the word 'Queued'"):
            _ = workflow.parse(repository_text().replace("new.shown=New", "new.shown=Queued"))
