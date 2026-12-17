"""Tests for the check that a push body gives no second action."""
from __future__ import annotations

import unittest

from scripts.notify import push_texts
from scripts.notify.user_action import (ActionRequired, NoActionRequired, SessionLine, action_conflicts,
                                        notification_message, phone_message, read_notification)

TILE = ActionRequired("On natedev, in the tile pane, type: Go: run the refused command")


class ActionConflictTests(unittest.TestCase):
    def test_every_catalog_example_gives_one_action(self) -> None:
        for entry in push_texts.catalog():
            for example in entry.examples:
                rendered = push_texts.render_entry(entry, example.values)
                with self.subTest(id=entry.id, example=example.name):
                    self.assertEqual(action_conflicts(rendered.action, rendered.body), [])

    def test_the_tile_push_gives_a_second_action_in_a_second_session(self) -> None:
        body = ("Auto mode refused 1 command in tile. It stops the tile unit's two deadlocked test runs"
                + " (process groups 3137969 and 3138422). Type ! kill -TERM -3137969 -3138422 in the cargo-liner session..")
        self.assertEqual(action_conflicts(TILE, body), [
            'the body says to type "kill -TERM -3137969 -3138422", which the Action line does not hold',
            "the body names the cargo-liner pane or session, which the Action line does not name"])

    def test_each_form_of_a_second_action(self) -> None:
        for body in ("Then type: /resume.", "Run ! ls -la now.", "Answer in the cargo-liner session.",
                     "The cargo-liner pane shows the prompt.", "In the Claude session named natedev, reply go."):
            with self.subTest(body=body):
                self.assertEqual(len(action_conflicts(TILE, body)), 1)

    def test_words_that_give_no_second_action(self) -> None:
        for body in ("You approved it.", "The pane shows the prompt.", "It does no work until you type the go.",
                     "A type of build failed.", "Done! The build works.", "The tile session waits.",
                     "The tile session waits.", "a != b", "tile's session waits.", "In a Claude session, it waits."):
            with self.subTest(body=body):
                self.assertEqual(action_conflicts(TILE, body), [])

    def test_session_counts_are_not_names_but_explicit_numeric_names_are(self) -> None:
        for body in ("1 session did not restart.", "5 sessions did not restart.", "1 pane did not open."):
            with self.subTest(body=body):
                self.assertEqual(action_conflicts(TILE, body), [])
        self.assertEqual(action_conflicts(TILE, "The session named 1 needs input."), [
            "the body names the 1 pane or session, which the Action line does not name"])

    def test_text_the_action_line_holds_is_one_action(self) -> None:
        action = ActionRequired("On natedev, in the trunk pane, type: Go: remove arrange_jacks/")
        self.assertEqual(action_conflicts(action, "Type Go: remove arrange_jacks/ in the trunk pane."), [])

    def test_an_action_with_no_pane_checks_only_what_to_type(self) -> None:
        action = ActionRequired("Wake the Mac or check its network.")
        self.assertEqual(action_conflicts(action, "The cargo-liner session waits."), [])
        body = "Then type /whoami."
        self.assertEqual(len(action_conflicts(action, body)), 1)
        self.assertEqual(action_conflicts(NoActionRequired(), body), [])


class PhoneMessageTests(unittest.TestCase):
    def test_one_empty_line_separates_the_header_from_the_body_on_the_phone(self) -> None:
        action, session = ActionRequired("choose a branch"), SessionLine("trunk")
        self.assertEqual(phone_message(action, "Two branches are ready.", session),
                         "Session: trunk\nAction: choose a branch\n\nTwo branches are ready.")
        self.assertEqual(notification_message(action, "Two branches are ready.", session),
                         "Session: trunk\nAction: choose a branch\nTwo branches are ready.")

    def test_a_message_without_a_header_or_a_body_gets_no_empty_line(self) -> None:
        self.assertEqual(phone_message(NoActionRequired(), "Done."), "Done.")
        self.assertEqual(phone_message(ActionRequired("choose a branch"), ""), "Action: choose a branch")

    def test_a_logged_phone_post_reads_back_the_same_body(self) -> None:
        action, session = ActionRequired("choose a branch"), SessionLine("trunk")
        posted = phone_message(action, "Two branches are ready.", session)
        self.assertEqual(read_notification(posted, "Session: trunk\nAction: choose a branch"),
                         (action, "Two branches are ready.", session))


if __name__ == "__main__":
    _ = unittest.main()
