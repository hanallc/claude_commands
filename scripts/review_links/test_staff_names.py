"""Test role colors with private staff rows and configuration files."""
from __future__ import annotations

from dataclasses import replace
import os
import re
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.accounts import account_colors
from scripts.production import staff
from scripts.review_links import staff_names


def without_role_colors(markup: str) -> str:
    """Keep layout assertions independent of the new name color spans."""
    markup = re.sub(r'<span class="staff-name" data-color-text="role\.[^"]+" style="color:#[a-fA-F0-9]{6}">([^<]*)</span>',
                    r'\1', markup)
    return re.sub(r'(<option\b[^>]*?) style="(?:color|--staff-color):#[a-fA-F0-9]{6}"', r'\1', markup)


class StaffNameTests(unittest.TestCase):
    def test_feed_reads_each_staff_file_change_on_the_next_interval(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "staff.json"
            row = staff.StaffRow(staff.StaffId("unit"), "unit", "Anna", staff.StaffRoot(), current_session=staff.StaffId("unit"))

            def snapshot() -> staff.StaffSnapshot:
                return staff.StaffSnapshot((replace(row, name=path.read_text()),))

            _ = path.write_text("Anna")
            original = path.stat()
            feed = staff_names.FeedStaffNames()
            with (patch.object(staff, "record_path", return_value=path),
                  patch.object(staff, "is_owner", return_value=True),
                  patch.object(staff, "snapshot", side_effect=snapshot) as load,
                  patch.object(account_colors, "role_colors", side_effect=[{}, {"role.worker": "blue"}, {}, {}])):
                self.assertIn("Anna", feed.read().rows)
                self.assertEqual(feed.read().colors, {"role.worker": "blue"})
                load.assert_called_once()
                _ = path.write_text("Ella")
                os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
                self.assertIn("Ella", feed.read().rows)
                new = path.with_suffix(".new")
                _ = new.write_text("Sara")
                os.utime(new, ns=(original.st_atime_ns, original.st_mtime_ns))
                _ = new.replace(path)
                self.assertIn("Sara", feed.read().rows)
                self.assertEqual(load.call_count, 3)

    def test_role_labels_use_accounts_colors_and_escape_the_text(self) -> None:
        colors = {"role.showrunner": "#123456", "role.unit-director": "yellow",
                  "role.worker": "bright-blue", "role.producer": "pink"}
        with patch.object(account_colors, "role_colors", return_value=colors):
            names = staff_names.StaffNames(staff.StaffSnapshot(()))
        for role, group in (("producer", "producers"), ("showrunner", "showrunners"), ("unit", "units"),
                            ("unit director", "units"), ("merge director", "units"), ("style director", "units"),
                            ("worker", "workers")):
            with self.subTest(role=role):
                color = account_colors.role_color(group, colors)
                assert isinstance(color, account_colors.StaffRoleColor)
                self.assertEqual(names.role_label(role, '<Role & "text">'),
                    f'<span class="staff-name" data-color-text="{color.key}" style="color:{color.css}">'
                    + '&lt;Role &amp; &quot;text&quot;&gt;</span>')
        self.assertEqual(names.role_label("unlisted", "<Role>"), "&lt;Role&gt;")
        with patch.object(account_colors, "role_colors", return_value={"role.worker": "invalid"}):
            uncolored = staff_names.StaffNames(staff.StaffSnapshot(()))
        self.assertIsInstance(uncolored.label_color("unlisted"), account_colors.NoAccountColor)
        no_color = account_colors.NoAccountColor()
        with patch.object(account_colors, "role_color", return_value=no_color):
            self.assertIs(uncolored.label_color("worker"), no_color)
        self.assertEqual(uncolored.role_label("worker", "Worker"), "Worker")
        self.assertEqual(uncolored.role_label("unit", "Unit"), "Unit")
        self.assertEqual(uncolored.role_labels(), {})

    def test_every_role_uses_the_accounts_keys_and_current_config(self) -> None:
        kinds: tuple[staff.Kind, ...] = ("showrunner", "unit", "worker", "producer")
        rows = tuple(staff.StaffRow(staff.StaffId(kind), kind, "Name " + kind, staff.StaffRoot(),
                                   current_session=staff.StaffId(kind)) for kind in kinds)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"CONF_DIR": directory}):
            path = Path(directory) / "statusline.conf"
            _ = path.write_text("role.showrunner=#123456\nrole.unit-director=yellow\nrole.worker=bright-blue\nrole.producer=pink\n")
            names = staff_names.StaffNames(staff.StaffSnapshot(rows))
            for row, group in zip(rows, ("showrunners", "units", "workers", "producers")):
                color = account_colors.staff_role_color(row, names.colors)
                self.assertIsInstance(color, account_colors.StaffRoleColor)
                assert isinstance(color, account_colors.StaffRoleColor)
                self.assertEqual(color.key, account_colors.ROLE_COLOR_KEYS[group])
                self.assertEqual(names.style(row.id), f' style="color:{color.css}"')
                self.assertEqual(names.style(row.name), names.style(row.id))
                self.assertEqual(names.style(row.name, prop="--staff-color"), f' style="--staff-color:{color.css}"')
                self.assertIn(f'data-color-text="{color.key}" style="color:{color.css}"', names.html(row.id, row.name))
            self.assertEqual(names.html("nate"), "nate")
            # A unit with no staff entry gets the same span as a registered unit, from the one copy of the markup.
            self.assertEqual(names.unit_open() + rows[1].name + "</span>", names.html(rows[1].id, rows[1].name))
            self.assertEqual(names.html("<unknown>"), "&lt;unknown&gt;")
            _ = path.write_text(path.read_text().replace("#123456", "#abcdef"))
            self.assertIn('color:#abcdef', staff_names.StaffNames(staff.StaffSnapshot(rows)).html(rows[0].id))
            duplicate = replace(rows[1], name=rows[0].name)
            self.assertEqual(staff_names.StaffNames(staff.StaffSnapshot((rows[0], duplicate))).html(rows[0].name), rows[0].name)
