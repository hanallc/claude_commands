"""Check the sites that cargo style sites --all sends to the ledger."""

from __future__ import annotations

from unittest import mock
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import cast, override

from scripts.style.style_reader_test_support import listed_sites
from scripts.style import style_ledger, style_reader
from scripts.style.ledger_test_support import LedgerTestCase

SiteRow = tuple[str, str, str, str, int, str]


class RustMembershipTests(LedgerTestCase):
    rule_id: str = ""
    tip: str = ""
    reply_path: Path = Path()
    calls_path: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.rule_id = self.rule("words", "tier: B\nfamily: names\ninput_scope: file\npre_filter: 'banned'\n")
        self.write(self.sources[0], "// banned name\n")
        self.tip = self.commit("Add a banned word")
        self.reply_path = self.root / "sites-reply.json"
        self.calls_path = self.root / "sites-calls.txt"
        binary = self.root / "cargo-style"
        _ = binary.write_text(
            f"#!{sys.executable}\n"
            + "import json, pathlib, sys\n"
            + f"with open({str(self.calls_path)!r}, 'a') as calls:\n"
            + "    calls.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            + f"sys.stdout.write(pathlib.Path({str(self.reply_path)!r}).read_text())\n"
        )
        binary.chmod(0o755)
        client = style_reader.ReaderClient(binary)
        _ = self.enterContext(mock.patch.object(style_reader, "read_listed_rules", client.read_listed_rules))
        _ = self.enterContext(mock.patch.object(style_ledger.Ledger, "_ticket_snapshot_available", return_value=False))

    def reply(self, *, schema: int = 2, tip: str = "", pins: dict[str, str] | None = None) -> None:
        rule_pins = {self.rule_id: self.blob(self.rule_id)} if pins is None else pins
        rows = [{"file": self.sources[0], "line": 7, "text": "the Rust row", "site_id": "0" * 64}]
        _ = self.reply_path.write_text(json.dumps({
            "schema": schema,
            "observed": {"tip": tip or self.tip, "rule_pins": rule_pins, "ledger_revision": "absent"},
            "rules": {rule: rows for rule in rule_pins},
        }) + "\n")

    def stored_sites(self, ledger: style_ledger.Ledger) -> list[SiteRow]:
        with closing(sqlite3.connect(ledger.database)) as connection:
            return cast(list[SiteRow], connection.execute(
                "SELECT rule,rule_blob,tip,path,line,text FROM listed_sites WHERE tip=? ORDER BY path,line",
                (self.tip,)).fetchall())

    def calls(self) -> list[list[str]]:
        return [cast(list[str], json.loads(line)) for line in self.calls_path.read_text().splitlines()]

    def test_rust_membership_stores_the_reply_sites_at_the_new_tip(self) -> None:
        self.reply()
        ledger = self.ledger()

        ledger.set_tip(self.tip)

        self.assertEqual(self.stored_sites(ledger),
                         [(self.rule_id, self.blob(self.rule_id), self.tip, self.sources[0], 7, "the Rust row")])
        self.assertEqual([(site.path, site.crate, site.line, site.text) for site in listed_sites(ledger, self.rule_id)],
                         [(self.sources[0], "crates/alpha", 7, "the Rust row")])
        call, = self.calls()
        self.assertEqual(call[0], "sites")
        self.assertEqual(call[-3:], ["--tip", self.tip, "--all"])
        self.assertEqual(Path(call[call.index("--ledger") + 1]), ledger.database)

    def test_rust_membership_refuses_a_reply_with_other_inputs(self) -> None:
        for name, tip, pins, schema, message in (
            ("rule pins", "", {self.rule_id: "0" * 40}, 2, "listed rules"),
            ("tip", self.initial_tip, None, 2, "listed tip"),
            ("schema", "", None, 1, "schema 1"),
        ):
            with self.subTest(name):
                self.reply(schema=schema, tip=tip, pins=pins)
                ledger = self.ledger()

                with self.assertRaisesRegex(style_ledger.LedgerError, message):
                    ledger.set_tip(self.tip)

                self.assertEqual(self.stored_sites(ledger), [])

    def compare_lines(self, ledger: style_ledger.Ledger, name: str) -> list[str]:
        return (ledger.database.parent / name).read_text().splitlines()

    def test_rust_membership_writes_one_compare_line_with_the_python_sites(self) -> None:
        self.reply()
        ledger = self.ledger()

        ledger.set_tip(self.tip)

        line, = self.compare_lines(ledger, style_ledger.MEMBERSHIP_COMPARE)
        self.assertRegex(line, rf" tip {self.tip[:10]} python 1 sites [0-9.]+ s rust 1 sites [0-9.]+ s "
                         + "differ: 1 only in python, 1 only in rust$")
        header, python_only, rust_only = self.compare_lines(ledger, style_ledger.MEMBERSHIP_DIFFERENCES)
        self.assertEqual(header, f"tip {self.tip}")
        self.assertTrue(python_only.startswith(f"  python only {self.rule_id} {self.sources[0]}:1 "))
        self.assertEqual(rust_only, f"  rust only {self.rule_id} {self.sources[0]}:7 'the Rust row'")
        self.assertEqual(self.stored_sites(ledger),
                         [(self.rule_id, self.blob(self.rule_id), self.tip, self.sources[0], 7, "the Rust row")])

    def test_rust_membership_says_same_when_python_lists_the_same_sites(self) -> None:
        rule_pins = {self.rule_id: self.blob(self.rule_id)}
        _ = self.reply_path.write_text(json.dumps({
            "schema": 2,
            "observed": {"tip": self.tip, "rule_pins": rule_pins, "ledger_revision": "absent"},
            "rules": {self.rule_id: [{"file": self.sources[0], "line": 1, "text": "// banned name",
                                      "site_id": "0" * 64}]},
        }) + "\n")
        ledger = self.ledger()

        ledger.set_tip(self.tip)

        line, = self.compare_lines(ledger, style_ledger.MEMBERSHIP_COMPARE)
        self.assertRegex(line, rf" tip {self.tip[:10]} python 1 sites [0-9.]+ s rust 1 sites [0-9.]+ s same$")
        self.assertFalse((ledger.database.parent / style_ledger.MEMBERSHIP_DIFFERENCES).exists())
