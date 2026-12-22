"""Test the sample agent name in push text examples (List 3021)."""
from __future__ import annotations

from unittest import TestCase

from scripts.notify import push_samples, push_texts
from scripts.production import staff

AGENT_KEYS = frozenset(("session", "unit", "producer", "agent", "holder", "owner"))
# Senders that name a machine or a script, not an agent.
OTHER_SENDERS = frozenset(("natedev", "quota_alert"))


def member(number: int, kind: staff.Kind, name: str, *duties: staff.Duty) -> staff.StaffRow:
    identity = staff.StaffId(f"00000000-0000-4000-8000-{number:012x}")
    return staff.StaffRow(identity, kind, name, staff.StaffRoot(), current_session=identity, duties=duties)


class PushSampleTests(TestCase):
    def test_an_example_takes_the_current_name_of_the_duty_holder(self) -> None:
        entry = next(entry for entry in push_texts.catalog() if entry.id == "shutdown.restart_failed")
        for name in ("kestrel", "osprey"):
            with self.subTest(name=name):
                record = staff.StaffSnapshot((member(1, "showrunner", name, push_samples.DUTY),))
                typical, long_name = (push_samples.example_values(example, record) for example in entry.examples[:2])
                self.assertEqual(typical["session"], name)
                self.assertEqual(long_name["session"], f"{name}-account-migration-verification")
                self.assertIn(name, push_texts.render_entry(entry, typical).title)

    def test_no_holder_names_the_command_that_sets_one(self) -> None:
        entry = next(entry for entry in push_texts.catalog() if entry.id == "session.needs_go")
        with self.assertRaises(push_samples.SampleAgentMissing) as raised:
            _ = push_samples.example_values(entry.examples[0], staff.StaffSnapshot((member(1, "showrunner", "kestrel"),)))
        self.assertEqual(str(raised.exception), push_samples.missing_text())
        self.assertIn("agents duty move sample-alert-message-agent --to <showrunner>", push_samples.missing_text())

    def test_the_catalog_stores_no_agent_name(self) -> None:
        for entry in push_texts.catalog():
            for example in entry.examples:
                for key, value in example.values.items():
                    if value and (key in AGENT_KEYS or key == "sender" and value not in OTHER_SENDERS):
                        with self.subTest(text=entry.id, example=example.name, key=key):
                            self.assertRegex(value, push_samples.MARKER)

    def test_only_a_showrunner_takes_the_sample_duty(self) -> None:
        duty = (push_samples.DUTY,)
        self.assertTrue(staff.can_take_duty(member(1, "showrunner", "kestrel"), duty))
        for kind in ("producer", "unit"):
            with self.subTest(kind=kind):
                row = member(2, kind, "osprey")
                self.assertFalse(staff.can_take_duty(row, duty))
                self.assertTrue(staff.can_take_duty(row, (staff.Duty.SAVE_FAULTS,)))
