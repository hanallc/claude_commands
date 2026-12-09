"""Only the reserved staff name prefix selects the development path."""
import unittest


class DevelopmentRoleTests(unittest.TestCase):
    def test_staff_name_selects_the_development_path(self) -> None:
        from scripts.production.development_roles import is_test_role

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


if __name__ == "__main__":
    _ = unittest.main()
