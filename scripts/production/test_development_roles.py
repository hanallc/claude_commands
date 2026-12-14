"""Check the development role name and kind helpers."""
import unittest

from scripts.agents.staff_record import STAFF_KINDS, Kind
from scripts.production.development_roles import BaseKind, base_kind, is_test_kind, is_test_role


class DevelopmentRoleTests(unittest.TestCase):
    def test_staff_name_selects_the_development_path(self) -> None:
        cases = (
            ("i1716-gomez-4-worker", True),
            ("i1716-", True),
            ("director", False),
            ("i1716", False),
            ("i1716x-gomez-4-unit", False),
            ("fixture-i1716-gomez-4-producer", False),
            ("I1716-gomez-4-worker", False),
            ("", False),
        )
        for name, expected in cases:
            with self.subTest(name=name):
                self.assertIs(is_test_role(name), expected)

    def test_base_kind_and_test_kind_cover_every_staff_kind(self) -> None:
        cases: dict[Kind, tuple[BaseKind, bool]] = {
            "producer": ("producer", False),
            "showrunner": ("showrunner", False),
            "unit": ("unit", False),
            "worker": ("worker", False),
            "session": ("session", False),
            "test_producer": ("producer", True),
            "test_showrunner": ("showrunner", True),
            "test_unit": ("unit", True),
            "test_worker": ("worker", True),
        }
        self.assertEqual(set(STAFF_KINDS), set(cases))
        for kind, (expected_kind, expected_test) in cases.items():
            with self.subTest(kind=kind):
                self.assertEqual(base_kind(kind), expected_kind)
                self.assertIs(is_test_kind(kind), expected_test)


if __name__ == "__main__":
    _ = unittest.main()
