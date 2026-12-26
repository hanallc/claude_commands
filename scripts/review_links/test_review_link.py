"""Exercise snapshot creation through the CLI without contacting Tailscale."""
from __future__ import annotations
from scripts.lint.memory_test_support import write_config_fixture

import html
import fcntl
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit
from unittest.mock import patch


from scripts.lib import conf
from scripts.lib.in_process_test_support import call_main
from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.production import list_records, list_settings, test_the_list, the_list
from scripts.production.cli_fixture import process_boundary, process_boundary_for_case
from scripts.review_links import review_link, serve
from scripts.review_links.server_test_support import started_review_server


from typing import Literal, cast, override
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

SCRIPT = Path(__file__).with_name("review_link.py")
TAILSCALE_IP = "198.51.100.30"


def setUpModule() -> None:
    configuration = Path(unittest.enterModuleContext(tempfile.TemporaryDirectory()))
    _ = write_config_fixture(configuration / "review_links.conf",
        "server_port=8765\nsnapshot_allocation_tries=10\n")
    _ = write_config_fixture(configuration / "change_review.conf",
        "review_links_directory=~/.local/share/review-links\n")
    # A private showrunner state root keeps server startup recovery off the live List.
    _ = cast(object, unittest.enterModuleContext(patch.dict(os.environ, {
        "CONF_DIR": str(configuration), "SHOWRUNNER_STATE_DIR": str(configuration / "showrunner-state")})))


class ReviewPage(HTMLParser):
    """Text a browser can display as the title and offline fallback."""

    def __init__(self, document: str) -> None:
        super().__init__(convert_charrefs=True)
        self.title: list[str] = []
        self.fallback: list[str] = []
        self.in_title: bool = False
        self.in_pre: bool = False
        self.feed(document)

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "title":
            self.in_title = True
        if tag == "pre":
            self.in_pre = True

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False
        if tag == "pre":
            self.in_pre = False

    @override
    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title.append(data)
        if self.in_pre:
            self.fallback.append(data)


class PrivateNameTests(unittest.TestCase):
    def test_atomic_temporary_names_are_private_for_metadata_and_public_files(self) -> None:
        for target in (".index.json", ".index.lock", ".review-link-delivery-abc123.json",
                       ".review-link-changes.json", ".review-link-browser.json", "report.1.2.html"):
            for name in (f".{target}.123.456.tmp", f".{target}.123.456.TMP".upper()):
                with self.subTest(name=name):
                    self.assertTrue(review_link.private_name(name))
        for name in (".index.json.bak", "index.json"):
            with self.subTest(name=name):
                self.assertFalse(review_link.private_name(name))

    def test_private_names_ignore_case_without_hiding_similar_public_names(self) -> None:
        for name, expected in (
            (".index.json", True),
            (".INDEX.JSON", True),
            (".Index.Json", True),
            (".index.lock", True),
            (".INDEX.LOCK", True),
            (".Index.Lock", True),
            (".review-link-", True),
            (".review-link-x", True),
            (".Review-Link-x", True),
            (".REVIEW-LINK-X", True),
            ("index.json", False),
            (".index.json.bak", False),
            (".index.locked", False),
            (".review-link", False),
            ("review-link-draft.txt", False),
            ("draft.txt", False),
        ):
            with self.subTest(name=name):
                self.assertEqual(review_link.private_name(name), expected)


class ReviewLinkTests(unittest.TestCase):
    root: Path = Path()
    snapshots: Path = Path()
    env: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="review-link-test-")))
        home = self.root / "home"
        home.mkdir()
        self.snapshots = home / ".local/share/review-links"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        tailscale = bin_dir / "tailscale"
        ip_command = ["ip", "-4"]
        if sys.platform == "darwin":
            ip_command.insert(0, "--socket=/var/run/tailscaled.socket")
        _ = tailscale.write_text(
            "\n".join([
                f"#!{sys.executable}",
                "import sys",
                f"if sys.argv[1:] != {ip_command!r}:",
                "    raise SystemExit('unexpected tailscale command: ' + repr(sys.argv[1:]))",
                f"print({TAILSCALE_IP!r})",
                "",
            ]),
            encoding="utf-8",
        )
        tailscale.chmod(0o755)
        self.env = {
            **os.environ,
            "HOME": str(home),
            **interpreter_cache_environment(self.root / "cache"),
            "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
            "CLAUDE_CODE_SESSION_ID": "12345678-abcd-4321-abcd-123456789abc",
        }
        _ = self.env.pop("REVIEW_LINKS_ROOT", None)
        _ = self.env.pop("REVIEW_LINKS_HOST", None)

    def source(self, name: str, contents: str) -> Path:
        path = self.root / name
        _ = path.write_text(contents, encoding="utf-8")
        return path

    def run_link(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        if process_boundary_for_case(self):
            return subprocess.run(
                ["/bin/bash", str(SCRIPT.parents[1] / "lib/py"), str(SCRIPT), *arguments], env=self.env,
                text=True, capture_output=True, check=False, timeout=TEST_HANG_GUARD_SECS,
            )
        return call_main(lambda: review_link.main(list(arguments)), [SCRIPT, *arguments], env=self.env)

    def test_report_link_selects_the_callers_working_study(self) -> None:
        fixture = test_the_list.TheListTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        keeper = test_the_list.MORTY.id
        list_settings.write_model(list_records.folder(keeper), list_settings.Model.NEW)
        os.environ["REVIEW_LINKS_HOST"] = "natedev"
        draft = str(self.source("report.md", "The page works."))

        def publish(*options: str) -> tuple[str, str]:
            with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors:
                self.assertEqual(review_link.main([draft, *options]), 0, errors.getvalue())
            return output.getvalue(), errors.getvalue()

        working = list_records.ItemState.WORKING
        code = the_list.add(keeper, "Fix the page", owner=keeper, source="nate",
                            changes={"item_type": list_records.ItemType.BUG, "state": working})
        other = fixture.add(changes={"item_type": list_records.ItemType.PROPOSAL, "state": working})
        link, errors = publish()
        self.assertEqual(errors, "")
        question = the_list.add(keeper, "Which page?", owner=keeper, source="nate",
                                changes={"item_type": list_records.ItemType.QUESTION, "state": working})
        store = list_records.item_store(keeper)
        with store.locked():
            the_list.save_item(store, replace(question, item_type=list_records.NoItemType.ABSENT,
                               keyless_question_kind=list_records.QuestionItemKind.TO_NATE,
                               report=list_records.ListReport(list_records.ReportKind.INVESTIGATION, "page", "Study")))
        question = list_records.load(keeper, question.id)
        with self.subTest(case="keyless Question"):
            self.assertEqual(publish(), (link, ""))
            self.assertEqual(list_records.load(keeper, question.id), question)
        first = the_list.add(keeper, "Study the page", owner=keeper, source="nate",
                             changes={"item_type": list_records.ItemType.INVESTIGATION, "state": working})
        entry, = store.folder().parent.glob(f".*-projection/{other.id}.json.z")
        entry.unlink()
        with self.subTest(case="missing summary"):
            self.assertEqual(publish(), (link, ""))
        saved = list_records.load(keeper, first.id)
        self.assertIs(list_records.shown_step(saved), list_records.WorkStep.REPORTING)
        self.assertEqual(publish(), (link, ""))
        self.assertEqual(list_records.load(keeper, first.id), saved)
        proposal = the_list.update(keeper, first.id, {"item_type": list_records.ItemType.PROPOSAL}, source="nate")
        self.assertIn(first.id, publish("--list-item", code.id)[1])
        self.assertEqual(list_records.load(keeper, first.id), proposal)
        self.assertEqual(publish("--list-item", first.id), (link, ""))
        self.assertIs(list_records.shown_step(list_records.load(keeper, first.id)), list_records.WorkStep.REPORTING)
        restarted = the_list.update(keeper, first.id, {"item_type": list_records.ItemType.INVESTIGATION}, source="nate")
        self.assertIs(list_records.shown_step(restarted), list_records.WorkStep.INVESTIGATING)
        second = the_list.add(keeper, "Study the menu", owner=keeper, source="nate",
                              changes={"item_type": list_records.ItemType.PROPOSAL, "state": working})
        refreshed, hint = publish()
        self.assertEqual(refreshed, link)
        self.assertEqual(len(hint.splitlines()), 1)
        for word in (first.id, second.id, "--list-item"):
            self.assertIn(word, hint)
        self.assertEqual(list_records.load(keeper, first.id), restarted)
        self.assertEqual(publish("--list-item", first.id), (link, ""))
        saved = list_records.load(keeper, first.id)
        self.assertIs(list_records.shown_step(saved), list_records.WorkStep.REPORTING)
        self.assertEqual([row.what.worker for row in saved.log if isinstance(row.what, list_records.StepStarted)
                          and row.what.step is list_records.WorkStep.REPORTING], [keeper] * 3)
        for item in (code, other, second):
            self.assertEqual(list_records.load(keeper, item.id), item)

    @process_boundary
    def test_standalone_help_runs_without_pythonpath_from_another_directory(self) -> None:
        environment = dict(self.env)
        _ = environment.pop("PYTHONPATH", None)
        result = subprocess.run(
            ["/bin/bash", str(SCRIPT.parents[1] / "lib/py"), str(SCRIPT), "--help"], env=environment, cwd=self.root,
            text=True, capture_output=True, check=False, timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage:", result.stdout)

    def test_a_snapshot_input_with_an_atomic_temporary_name_is_refused_before_publication(self) -> None:
        source = self.source(".draft.txt.123.456.tmp", "private unfinished content")
        with patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.snapshots), "REVIEW_LINKS_HOST": "natedev"}):
            with self.assertRaisesRegex(ValueError, "reserved snapshot filename"):
                _ = review_link.snapshot([source])
        self.assertFalse(self.snapshots.exists())
        self.assertFalse((self.snapshots / ".index.json").exists())

    def linked_snapshot(self, url: str) -> Path:
        address = urlsplit(url)
        expected_host = self.env.get("REVIEW_LINKS_HOST", TAILSCALE_IP).rstrip(".")
        self.assertEqual((address.scheme, address.hostname, address.port), ("http", expected_host, 8765))
        self.assertEqual((address.query, address.fragment), ("", ""))
        destination = self.snapshots / unquote(address.path).lstrip("/")
        self.assertTrue(destination.resolve().is_relative_to(self.snapshots.resolve()))
        self.assertTrue(destination.is_file(), url)
        return destination

    def test_named_snapshot_uses_a_flat_id_and_tailscale_ipv4_url(self) -> None:
        source = self.source("notes.txt", "ready for review\n")
        self.env["TZ"] = "Pacific/Honolulu"
        result = self.run_link(str(source), "--name", "draft")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        snapshot = self.linked_snapshot(result.stdout.strip())
        self.assertEqual(len(snapshot.relative_to(self.snapshots).parts), 2)
        self.assertRegex(snapshot.parent.name, r"^[a-z0-9]{6}$")
        self.assertEqual(snapshot.name, source.name)
        self.assertEqual(snapshot.read_bytes(), source.read_bytes())

    def test_snapshot_url_keeps_the_host_port_and_quoted_relative_path(self) -> None:
        path = self.snapshots / "abcdef" / "notes #%.html"
        with patch.dict(os.environ, {"REVIEW_LINKS_HOST": "custom.tail.example.ts.net."}):
            self.assertEqual(review_link.snapshot_url(self.snapshots, path),
                "http://custom.tail.example.ts.net:8765/abcdef/notes%20%23%25.html")
        self.assertFalse(self.snapshots.exists())

    def test_snapshot_publication_uses_the_shared_url_function(self) -> None:
        source = self.source("notes #%.txt", "fixture")
        with (patch.dict(os.environ, {"REVIEW_LINKS_HOST": "fixture.example"}),
              patch.object(review_link, "snapshot_url", wraps=review_link.snapshot_url) as shared_url):
            urls = review_link.snapshot_at(self.snapshots, [source])
        self.assertEqual(len(urls), 1)
        self.assertRegex(urls[0], r"^http://fixture\.example:8765/[a-z0-9]{6}/notes%20%23%25\.txt$")
        shared_url.assert_called_once_with(self.snapshots, next(self.snapshots.glob("*/notes #%.txt")),
                                           host="fixture.example", port=8765)

    def test_missing_session_id_still_uses_a_flat_id(self) -> None:
        _ = self.env.pop("CLAUDE_CODE_SESSION_ID")
        source = self.source("manual.txt", "manual launch")
        result = self.run_link(str(source))
        self.assertEqual(result.returncode, 0, result.stderr)
        snapshot = self.linked_snapshot(result.stdout.strip())
        self.assertEqual(len(snapshot.relative_to(self.snapshots).parts), 2)
        self.assertRegex(snapshot.parent.name, r"^[a-z0-9]{6}$")

    def test_ipv4_url_with_a_twenty_character_filename_fits_sixty_characters(self) -> None:
        source = self.source("1234567890123456.txt", "short link")
        result = self.run_link(str(source))
        self.assertEqual(result.returncode, 0, result.stderr)
        snapshot = self.linked_snapshot(result.stdout.strip())
        self.assertEqual(snapshot.name, source.name)
        self.assertLessEqual(len(result.stdout.strip()), 60)

    def test_explicit_host_override_is_not_shortened(self) -> None:
        self.env["REVIEW_LINKS_HOST"] = "custom.tail.example.ts.net."
        self.env["PATH"] = str(self.root / "no-tailscale")
        source = self.source("notes.txt", "override")
        result = self.run_link(str(source))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.linked_snapshot(result.stdout.strip()).read_bytes(), source.read_bytes())

    def test_tailscale_reader_uses_the_configured_timeout_for_both_versions(self) -> None:
        timeout = 1.75
        configuration = self.root / "config"
        _ = write_config_fixture(configuration / "review_links.conf", f"tailscale_timeout_seconds={timeout}\n")
        addresses: dict[Literal[4, 6], str] = {4: TAILSCALE_IP, 6: "2001:db8::1"}
        with patch.dict(os.environ, {"CONF_DIR": str(configuration)}):
            for platform, prefix, warning in (
                ("linux", ["tailscale"], ""),
                ("darwin", ["tailscale", "--socket=/var/run/tailscaled.socket"],
                 "Warning: client and server versions differ\n"),
            ):
                for version, output in addresses.items():
                    argv = [*prefix, "ip", f"-{version}"]

                    def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
                        self.assertEqual(command, argv)
                        self.assertEqual(options, {"capture_output": True, "text": True, "check": True, "timeout": timeout})
                        return subprocess.CompletedProcess(command, 0, stdout=output + "\n", stderr=warning)

                    with (self.subTest(platform=platform, version=version), patch.object(sys, "platform", platform),
                          patch.object(subprocess, "run", side_effect=run) as call):
                        self.assertEqual(review_link.tailscale_ip(version), output)
                        call.assert_called_once()

    def test_tailscale_reader_rejects_missing_or_wrong_version_ipv6(self) -> None:
        argv = ["tailscale", "ip", "-6"]
        for output in ("", "192.0.2.254"):
            with (self.subTest(output=output),
                  patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(argv, 0, stdout=output)),
                  self.assertRaises(ValueError)):
                _ = review_link.tailscale_ip(6)

    def test_missing_or_invalid_tailscale_ipv4_refuses_without_creating_a_snapshot(self) -> None:
        source = self.source("notes.txt", "must not be copied")
        tailscale = self.root / "bin" / "tailscale"
        for output, exit_code in (("", 0), ("2001:db8::1", 0), ("natedev", 0), ("", 1)):
            with self.subTest(output=output, exit_code=exit_code):
                _ = tailscale.write_text(
                    f"#!{sys.executable}\nprint({output!r})\nraise SystemExit({exit_code})\n", encoding="utf-8",
                )
                result = self.run_link(str(source))
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout.strip(), "")
                self.assertTrue(result.stderr.strip())
                self.assertFalse(self.snapshots.exists())

    @process_boundary
    def test_a_second_call_keeps_the_url_and_serves_the_edited_content(self) -> None:
        source = self.source("draft.txt", "first version")
        first = self.run_link(str(source), "--name", "draft")
        self.assertEqual(first.returncode, 0, first.stderr)
        old_snapshot = self.linked_snapshot(first.stdout.strip())
        _ = source.write_text("revised version", encoding="utf-8")
        second = self.run_link(str(source), "--name", "draft")
        self.assertEqual(second.returncode, 0, second.stderr)
        new_snapshot = self.linked_snapshot(second.stdout.strip())
        self.assertEqual(first.stdout.strip(), second.stdout.strip())
        self.assertEqual(old_snapshot.parent, new_snapshot.parent)
        self.assertEqual(old_snapshot.read_text(encoding="utf-8"), "revised version")
        self.assertEqual(new_snapshot.read_text(encoding="utf-8"), "revised version")
        with started_review_server(("127.0.0.1", 0), self.snapshots) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=TEST_HANG_GUARD_SECS)
            try:
                connection.request("GET", urlsplit(first.stdout.strip()).path)
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), b"revised version")
            finally:
                connection.close()
                server.shutdown()
                thread.join(TEST_HANG_GUARD_SECS)

    @process_boundary
    def test_a_different_file_set_gets_a_new_id(self) -> None:
        first = self.source("first.txt", "first")
        second = self.source("second.txt", "second")
        single = self.run_link(str(first))
        bundle = self.run_link(str(first), str(second))
        self.assertEqual(single.returncode, 0, single.stderr)
        self.assertEqual(bundle.returncode, 0, bundle.stderr)
        self.assertNotEqual(self.linked_snapshot(single.stdout.strip()).parent,
                            self.linked_snapshot(bundle.stdout.splitlines()[0]).parent)

    @process_boundary
    def test_sorted_resolved_file_paths_reuse_the_id_and_remove_obsolete_outputs(self) -> None:
        first = self.source("first.txt", "first")
        second = self.source("second.md", "# second")
        initial = self.run_link(str(first), str(second))
        self.assertEqual(initial.returncode, 0, initial.stderr)
        folder = self.linked_snapshot(initial.stdout.splitlines()[0]).parent
        obsolete = folder / "obsolete.html"
        _ = obsolete.write_text("old output", encoding="utf-8")
        old = time.time() - 6 * 24 * 60 * 60
        os.utime(folder, (old, old))
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        repeated = self.run_link(str(alias / second.name), str(first))
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(repeated.stdout.splitlines(), list(reversed(initial.stdout.splitlines())))
        self.assertFalse(obsolete.exists())
        self.assertGreater(folder.stat().st_mtime, old + 24 * 60 * 60)
        self.assertEqual((folder / second.name).read_bytes(), second.read_bytes())
        self.assertEqual({item.name for item in folder.iterdir()}, {first.name, second.name, "second.html"})

    @process_boundary
    def test_an_expired_id_gets_a_new_id_and_stale_index_entries_are_dropped(self) -> None:
        expired_source = self.source("expired.txt", "expired")
        other_source = self.source("other.txt", "other")
        initial = self.run_link(str(expired_source))
        self.assertEqual(initial.returncode, 0, initial.stderr)
        expired = self.linked_snapshot(initial.stdout.strip()).parent
        now = time.time()
        retention = conf.read("review_links").number("snapshot_retention_seconds")
        old = now - retention - 1
        os.utime(expired, (old, old))
        self.assertEqual(serve.sweep_snapshots(self.snapshots, now), 1)
        other = self.run_link(str(other_source))
        self.assertEqual(other.returncode, 0, other.stderr)
        index = (self.snapshots / ".index.json").read_text(encoding="utf-8")
        self.assertNotIn(str(expired_source.resolve()), index)
        self.assertNotIn(expired.name, index)
        repeated = self.run_link(str(expired_source))
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertNotEqual(initial.stdout, repeated.stdout)
        self.assertEqual(self.linked_snapshot(repeated.stdout.strip()).read_bytes(), expired_source.read_bytes())

    @process_boundary
    def test_differently_named_source_alias_keeps_both_links_working(self) -> None:
        original = self.source("original.txt", "one source, two published names")
        alias = self.root / "alias.txt"
        alias.symlink_to(original)
        first = self.run_link(str(original))
        second = self.run_link(str(alias))
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        original_url = first.stdout.strip()
        alias_url = second.stdout.strip()
        original_copy = self.linked_snapshot(original_url)
        alias_copy = self.linked_snapshot(alias_url)
        self.assertNotEqual(original_copy.parent, alias_copy.parent)
        self.assertEqual(original_copy.name, "original.txt")
        self.assertEqual(alias_copy.name, "alias.txt")
        with started_review_server(("127.0.0.1", 0), self.snapshots) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                for url in (original_url, alias_url):
                    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=TEST_HANG_GUARD_SECS)
                    try:
                        connection.request("GET", urlsplit(url).path)
                        response = connection.getresponse()
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.read(), original.read_bytes())
                    finally:
                        connection.close()
            finally:
                server.shutdown()
                thread.join(TEST_HANG_GUARD_SECS)
        repeated_original = self.run_link(str(original))
        repeated_alias = self.run_link(str(alias))
        self.assertEqual(repeated_original.returncode, 0, repeated_original.stderr)
        self.assertEqual(repeated_alias.returncode, 0, repeated_alias.stderr)
        self.assertEqual(repeated_original.stdout, first.stdout)
        self.assertEqual(repeated_alias.stdout, second.stdout)

    def test_reserved_names_refuse_the_whole_batch_before_writing(self) -> None:
        valid = self.source("valid.txt", "must not be copied")
        for name in (".index.json", ".index.lock", ".review-link-report.txt", ".review-link-draft.md",
                     ".INDEX.JSON", ".INDEX.LOCK", ".REVIEW-LINK-report.txt"):
            with self.subTest(name=name):
                reserved = self.source(name, "reserved input")
                result = self.run_link(str(valid), str(reserved))
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertIn("reserved snapshot filename", result.stderr)
                self.assertIn(name, result.stderr)
                self.assertFalse(self.snapshots.exists())
                self.assertEqual(reserved.read_text(encoding="utf-8"), "reserved input")

    @process_boundary
    def test_new_forces_a_separate_id_and_leaves_the_old_content(self) -> None:
        source = self.source("draft.txt", "first version")
        initial = self.run_link(str(source))
        self.assertEqual(initial.returncode, 0, initial.stderr)
        old_snapshot = self.linked_snapshot(initial.stdout.strip())
        _ = source.write_text("second version", encoding="utf-8")
        separate = self.run_link(str(source), "--new")
        self.assertEqual(separate.returncode, 0, separate.stderr)
        self.assertNotEqual(initial.stdout, separate.stdout)
        self.assertEqual(old_snapshot.read_text(encoding="utf-8"), "first version")
        self.assertEqual(self.linked_snapshot(separate.stdout.strip()).read_text(encoding="utf-8"), "second version")
        repeated = self.run_link(str(source))
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(repeated.stdout, separate.stdout)

    def test_markdown_renders_an_escaped_page_with_the_original_text_as_fallback(self) -> None:
        text = '# Review\n\n<script>alert("draft")</script>\n</pre> & café\n'
        source = self.source("review & notes.md", text)
        result = self.run_link(str(source))
        self.assertEqual(result.returncode, 0, result.stderr)
        snapshot = self.linked_snapshot(result.stdout.strip())
        self.assertEqual(snapshot.name, "review & notes.html")
        self.assertEqual((snapshot.parent / source.name).read_bytes(), source.read_bytes())
        document = snapshot.read_text(encoding="utf-8")
        page = ReviewPage(document)
        self.assertEqual("".join(page.title), source.name)
        self.assertEqual("".join(page.fallback), text)
        self.assertIn(html.escape(text), document)
        self.assertIn("viewport", document)
        self.assertIn("max-width", document)
        self.assertTrue("prefers-color-scheme" in document or "color-scheme: light dark" in document)

    def test_code_blocks_scroll_without_wrapping_and_raw_html_is_escaped_by_the_renderer(self) -> None:
        document = review_link.render_markdown("```\n" + "─" * 100 + "\n```\n\n<details>draft</details>", "draft.md")
        pre_style = document.split("pre {", 1)[1].split("}", 1)[0]
        self.assertIn("white-space: pre;", pre_style)
        self.assertIn("overflow-x: auto;", pre_style)
        self.assertIn("overflow-wrap: normal;", pre_style)
        self.assertNotIn("pre-wrap", pre_style)
        self.assertIn("&lt;details&gt;draft&lt;/details&gt;", document)
        self.assertIn("marked.use({renderer: {html(text)", document)
        self.assertIn("text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')", document)

    def test_text_and_source_keep_a_centered_column_without_limiting_tables(self) -> None:
        document = review_link.render_markdown("# Review\n\nhttps://example.com/" + "a" * 100, "review.md")
        body_style = document.split("body {", 1)[1].split("}", 1)[0]
        text_style = document.split(", #markdown-source {", 1)[1].split("}", 1)[0]
        table_style = document.split("table {", 1)[1].split("}", 1)[0]
        self.assertNotIn("max-width:", body_style)
        self.assertIn("overflow-wrap: anywhere;", body_style)
        self.assertIn("max-width: 48rem;", text_style)
        self.assertIn("margin-left: auto;", text_style)
        self.assertIn("margin-right: auto;", text_style)
        self.assertNotIn("48rem", table_style)

    def test_blocks_containing_tables_are_excluded_from_the_text_width_limit(self) -> None:
        document = review_link.render_markdown("> | Product | Price |\n> | --- | --- |\n> | Disk | $14.32 |", "quote.md")
        text_rule = document.split("<style>", 1)[1].split("max-width: 48rem;", 1)[0].rsplit("\n", 1)[1]
        self.assertEqual(text_rule, "main > :not(table):not(:has(table)), #markdown-source { ")

    def test_tables_fit_available_width_with_automatic_columns(self) -> None:
        document = review_link.render_markdown("| Product | Price |\n| --- | --- |\n| Disk | $14.32 |", "prices.md")
        table_style = document.split("table {", 1)[1].split("}", 1)[0]
        self.assertIn("display: table;", table_style)
        self.assertIn("width: 60%;", table_style)
        self.assertIn("table-layout: auto;", table_style)
        self.assertIn("max-width: 100%;", table_style)
        self.assertIn("margin-left: auto;", table_style)
        self.assertIn("margin-right: auto;", table_style)
        self.assertNotIn("width: max-content;", table_style)

    def test_multiple_files_share_one_snapshot_and_preserve_html_image_and_text_bytes(self) -> None:
        page = self.source("page.html", "<!doctype html><title>Existing</title><p>café</p>")
        text = self.source("notes.txt", "review text — unchanged\n")
        image = self.root / "image.png"
        _ = image.write_bytes(b"\x89PNG\r\n\x1a\n\x00\xff")
        result = self.run_link(str(page), str(image), str(text), "--name", "bundle")
        self.assertEqual(result.returncode, 0, result.stderr)
        urls = result.stdout.splitlines()
        self.assertEqual(len(urls), 3)
        copies = [self.linked_snapshot(url) for url in urls]
        self.assertEqual(len({copy.parent for copy in copies}), 1)
        for source, copy in zip((page, image, text), copies, strict=True):
            with self.subTest(source=source.name):
                self.assertEqual(copy.name, source.name)
                self.assertEqual(copy.read_bytes(), source.read_bytes())

    def test_a_directory_or_missing_file_refuses_the_whole_batch_without_copying(self) -> None:
        valid = self.source("valid.txt", "must not be copied")
        directory = self.root / "directory"
        directory.mkdir()
        for invalid in (directory, self.root / "missing.txt"):
            with self.subTest(invalid=invalid.name):
                result = self.run_link(str(valid), str(invalid))
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout.strip(), "")
                self.assertTrue(result.stderr.strip())
                self.assertFalse(self.snapshots.exists() and any(self.snapshots.iterdir()))

    def test_colliding_source_or_generated_filenames_refuse_without_copying(self) -> None:
        original = self.source("notes.md", "# Original Markdown\n")
        other_folder = self.root / "other"
        other_folder.mkdir()
        duplicate = other_folder / "notes.md"
        _ = duplicate.write_text("# A different document\n", encoding="utf-8")
        generated_collision = self.source("notes.html", "<title>Existing HTML</title>")
        for conflicting in (duplicate, generated_collision):
            with self.subTest(conflicting=conflicting):
                result = self.run_link(str(original), str(conflicting))
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout.strip(), "")
                self.assertTrue(result.stderr.strip())
                self.assertFalse(self.snapshots.exists() and any(self.snapshots.iterdir()))

    def test_casefold_collisions_refuse_both_sources_before_creating_a_snapshot(self) -> None:
        first_folder = self.root / "first"
        second_folder = self.root / "second"
        first_folder.mkdir()
        second_folder.mkdir()
        for first_name, second_name in (
            ("Report.txt", "report.txt"),
            ("Straße.txt", "STRASSE.txt"),
            ("Review.md", "review.HTML"),
        ):
            with self.subTest(first=first_name, second=second_name):
                first = first_folder / first_name
                second = second_folder / second_name
                _ = first.write_text("first report must not be replaced", encoding="utf-8")
                _ = second.write_text("different report", encoding="utf-8")
                result = self.run_link(str(first), str(second))
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout.strip(), "")
                self.assertIn("snapshot filename collision", result.stderr)
                self.assertIn(first.name, result.stderr)
                self.assertIn(second.name, result.stderr)
                self.assertFalse(self.snapshots.exists() and any(self.snapshots.iterdir()))


class SnapshotIdAllocationTests(unittest.TestCase):
    def test_concurrent_publishers_retain_both_index_entries_and_reuse_both_urls(self) -> None:
        with tempfile.TemporaryDirectory(prefix="review-concurrent-test-") as directory:
            root = Path(directory)
            sources = [root / "first.txt", root / "second.txt"]
            for source in sources:
                _ = source.write_text(source.name, encoding="utf-8")
            snapshots = root / "snapshots"
            start = threading.Barrier(2)
            second_lock_attempt = threading.Event()
            observations = threading.Lock()
            lock_attempts = 0
            index_reads = 0
            flock = fcntl.flock
            read_index = review_link.read_snapshot_index

            def observe_lock(descriptor: int, operation: int) -> None:
                nonlocal lock_attempts
                with observations:
                    lock_attempts += 1
                    if lock_attempts == 2:
                        second_lock_attempt.set()
                flock(descriptor, operation)

            def hold_first_read(folder: Path) -> dict[str, str]:
                nonlocal index_reads
                index = read_index(folder)
                with observations:
                    index_reads += 1
                    first_read = index_reads == 1
                if first_read:
                    # Keep the first read open until the other publisher is
                    # contending for the real lock, with a finite failure guard.
                    self.assertTrue(second_lock_attempt.wait(TEST_HANG_GUARD_SECS), "second publisher never attempted the lock")
                return index

            def publish(source: Path) -> list[str]:
                _ = start.wait(timeout=TEST_HANG_GUARD_SECS)
                return review_link.snapshot([source])

            with patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(snapshots), "REVIEW_LINKS_HOST": "natedev"}):
                with (patch.object(fcntl, "flock", side_effect=observe_lock),
                      patch.object(review_link, "read_snapshot_index", side_effect=hold_first_read),
                      ThreadPoolExecutor(max_workers=2) as workers):
                    runs = [workers.submit(publish, source) for source in sources]
                    urls = [run.result(timeout=TEST_HANG_GUARD_SECS) for run in runs]
                index = cast(dict[str, str], json.loads((snapshots / ".index.json").read_text(encoding="utf-8")))
                self.assertEqual(len(index), 2)
                self.assertEqual(lock_attempts, 2)
                self.assertEqual(index_reads, 2)
                for source, first_urls in zip(sources, urls, strict=True):
                    key = json.dumps([(str(source.resolve()), source.name)])
                    self.assertEqual(index[key], urlsplit(first_urls[0]).path.split("/")[1])
                    self.assertEqual(review_link.snapshot([source]), first_urls)

    def test_refresh_atomically_replaces_artifacts_and_the_index(self) -> None:
        with tempfile.TemporaryDirectory(prefix="review-atomic-test-") as directory:
            root = Path(directory)
            source = root / "draft.txt"
            _ = source.write_text("old", encoding="utf-8")
            snapshots = root / "snapshots"
            with patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(snapshots), "REVIEW_LINKS_HOST": "natedev"}):
                initial = review_link.snapshot([source])
                destination = snapshots / urlsplit(initial[0]).path.lstrip("/")
                _ = source.write_text("new", encoding="utf-8")
                replace = os.replace
                replaced: list[str] = []

                def observe(temporary: Path, target: Path) -> None:
                    self.assertEqual(temporary.parent, target.parent)
                    self.assertTrue(target.is_file())
                    if target == destination:
                        self.assertEqual(target.read_text(encoding="utf-8"), "old")
                        self.assertEqual(temporary.read_text(encoding="utf-8"), "new")
                    else:
                        self.assertEqual(target.name, ".index.json")
                        self.assertIsInstance(cast(object, json.loads(temporary.read_text(encoding="utf-8"))), dict)
                    replaced.append(target.name)
                    replace(temporary, target)

                with patch.object(os, "replace", side_effect=observe):
                    self.assertEqual(review_link.snapshot([source]), initial)
                self.assertEqual(replaced, [source.name, ".index.json"])
                self.assertEqual(destination.read_text(encoding="utf-8"), "new")
                self.assertEqual(
                    {file.relative_to(snapshots) for file in snapshots.rglob("*") if file.is_file()},
                    {Path(".index.json"), Path(".index.lock"), destination.relative_to(snapshots)},
                )

    def test_failed_refresh_keeps_the_previous_file_and_cleans_the_temporary(self) -> None:
        with tempfile.TemporaryDirectory(prefix="review-atomic-test-") as directory:
            root = Path(directory)
            source = root / "draft.txt"
            _ = source.write_text("old", encoding="utf-8")
            snapshots = root / "snapshots"
            with patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(snapshots), "REVIEW_LINKS_HOST": "natedev"}):
                initial = review_link.snapshot([source])
                index = (snapshots / ".index.json").read_bytes()
                _ = source.write_text("new", encoding="utf-8")
                with patch.object(os, "replace", side_effect=OSError("rename failed")):
                    with self.assertRaisesRegex(OSError, "rename failed"):
                        _ = review_link.snapshot([source])
                destination = snapshots / urlsplit(initial[0]).path.lstrip("/")
                self.assertEqual(destination.read_text(encoding="utf-8"), "old")
                self.assertEqual((snapshots / ".index.json").read_bytes(), index)
                self.assertEqual(
                    {file.relative_to(snapshots) for file in snapshots.rglob("*") if file.is_file()},
                    {Path(".index.json"), Path(".index.lock"), destination.relative_to(snapshots)},
                )

    def test_taken_id_retries_without_overwriting_the_existing_snapshot(self) -> None:
        with tempfile.TemporaryDirectory(prefix="review-id-test-") as directory:
            root = Path(directory)
            source = root / "source.txt"
            _ = source.write_text("new content", encoding="utf-8")
            snapshots = root / "snapshots"
            old = snapshots / "taken1"
            old.mkdir(parents=True)
            _ = (old / source.name).write_text("old content", encoding="utf-8")
            with (patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(snapshots), "REVIEW_LINKS_HOST": "natedev"}),
                  patch.object(secrets, "token_hex", side_effect=["taken1", "fresh2"])):
                urls = review_link.snapshot([source])
            self.assertEqual(urls, ["http://natedev:8765/fresh2/source.txt"])
            self.assertEqual((old / source.name).read_text(encoding="utf-8"), "old content")
            self.assertEqual((snapshots / "fresh2" / source.name).read_bytes(), source.read_bytes())

    def test_ten_taken_ids_fail_without_changing_the_existing_snapshot(self) -> None:
        with tempfile.TemporaryDirectory(prefix="review-id-test-") as directory:
            root = Path(directory)
            source = root / "source.txt"
            _ = source.write_text("new content", encoding="utf-8")
            snapshots = root / "snapshots"
            old = snapshots / "aaaaaa"
            old.mkdir(parents=True)
            _ = (old / source.name).write_text("old content", encoding="utf-8")
            with (patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(snapshots), "REVIEW_LINKS_HOST": "natedev"}),
                  patch.object(secrets, "token_hex", return_value="aaaaaa") as token_hex):
                with self.assertRaisesRegex(FileExistsError, "after 10 tries"):
                    _ = review_link.snapshot([source])
                self.assertEqual(token_hex.call_count, 10)
            self.assertEqual(set(snapshots.iterdir()), {old, snapshots / ".index.lock"})
            self.assertEqual((old / source.name).read_text(encoding="utf-8"), "old content")


if __name__ == "__main__":
    _ = unittest.main()
