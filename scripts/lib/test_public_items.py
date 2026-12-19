"""Check Hana promotions against private Git and Studio records."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import chdir
from dataclasses import dataclass, field
from enum import StrEnum
from io import StringIO
import os
from pathlib import Path
import runpy
import subprocess
import sys
from time import perf_counter
from typing import cast, override
from unittest.mock import patch
from urllib.parse import urlencode

from scripts.production import list_records
from scripts.console_text.test_support import accepting_console_text
from scripts.lib import public_items
from scripts.lib.fork_test_support import forked_main
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.rerun_test_support import ScriptRepositoryTestCase
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import record_store, staff, the_list
from scripts.review_links import go_ledger, list_page


_HANA = "git@github.com:hanallc/hana.git"
_CRATE = "crates/sample"
_LIB = f"{_CRATE}/src/lib.rs"
_INNER = f"{_CRATE}/src/inner.rs"


def fork_approval_reader() -> Callable[..., subprocess.CompletedProcess[str]]:
    """Use a fresh copy of the imported modules for each promotion in the matrix."""
    run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
    scripts = Path(__file__).resolve().parents[1]
    reader = scripts / "review_links/public_item_approvals.py"
    command = [str(scripts / "lib/py"), "-P", str(reader)]

    def launch(argv: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        if argv != command:
            return run(argv, **options)

        def main() -> None:
            sys.stdin = StringIO(cast(str, options["input"]))
            _ = runpy.run_path(str(reader), run_name="__main__")

        return forked_main(main, [str(reader)], cast(dict[str, str], options["env"]), Path.cwd(),
                           timeout=TEST_HANG_GUARD_SECS)

    return launch


class Approval(StrEnum):
    NO_ASK = "no ask"
    STUDIO = "studio approval"
    OPEN = "open ask"
    WITHDRAWN = "withdrawn ask"
    OTHER_ASK = "go request"
    NO_STUDIO_RECORD = "no studio record"


@dataclass(frozen=True)
class PromotionCase:
    title: str
    source: str
    waiting: tuple[str, ...] = ()
    before: dict[str, str] = field(default_factory=dict)
    after: dict[str, str] = field(default_factory=dict)
    package: str = "sample"
    source_file: str = _LIB
    autolib: bool = True
    manifest_extra: str = ""
    approval: Approval = Approval.NO_ASK
    ask_words: str = ""
    stop_text: str = ""


class PublicItemsTests(ScriptRepositoryTestCase):
    review_root: Path = Path()
    keeper_id: staff.StaffId = staff.StaffId("456ed21f-2847-4d7a-9799-4605613368a1")
    keeper: staff.StaffRow = staff.StaffRow(keeper_id, "producer", "morty", staff.StaffRoot(), current_session=keeper_id)

    @override
    def setUp(self) -> None:
        super().setUp()
        self.seed()
        self.review_root = self.root / "reviews"
        config = self.root / "config"
        config.mkdir()
        staff_file = self.root / "staff.json"
        self.environment.update(CONF_DIR=str(config), STAFF_FILE=str(staff_file), REVIEW_LINKS_ROOT=str(self.review_root),
                                SHOWRUNNER_STATE_DIR=str(self.root / "state"), USER_ZONE="America/New_York",
                                XDG_STATE_HOME=str(self.root / "xdg-state"))
        _ = cast(object, self.enterContext(patch.dict(os.environ, self.environment, clear=True)))
        _ = self.enterContext(patch.object(record_store, "configured_review_vaults", return_value=()))
        self.enterContext(accepting_console_text())
        _ = write_config_fixture(config / "console.conf", f"page.list.owner={self.keeper.id}\n")
        _ = write_config_fixture(config / "the_list.conf")
        _ = write_config_fixture(config / "statusline.conf", f"rebuild.cache={self.root / 'rebuild-cache'}\n")
        _ = staff_file.write_text(staff.StaffSnapshot((self.keeper,)).encode())
        _ = self.git("remote", "set-url", "origin", _HANA)

    def commit(self, edits: dict[str, str]) -> str:
        for name, content in edits.items():
            _ = self.write(self.repo / name, content)
        _ = self.git("add", "--all")
        _ = self.git("commit", "--allow-empty", "--quiet", "-m", "Change the fixture.")
        return self.git("rev-parse", "HEAD").stdout.strip()

    def check(self, base: str, tip: str, ref: str = public_items.MAIN_REF,
              ) -> public_items.ApprovedPromotion | public_items.OutsideHanaMain | public_items.WaitingPromotion:
        def git(*args: str) -> str:
            return self.git(*args).stdout

        def blobs(identities: set[str]) -> dict[str, bytes]:
            return public_items.read_blobs(self.repo, identities, timeout=5, environment=self.environment)

        return public_items.check(git, blobs, ref, base, tip)

    def ask(self, mode: Approval, what: str) -> str:
        keeper = self.keeper.id
        item = the_list.add(keeper, "Approve a public name", owner=keeper, source="nate", changes={})
        kind = list_records.AskKind.GO if mode is Approval.OTHER_ASK else list_records.AskKind.APPROVAL
        ask = the_list.add_ask(keeper, item.id, kind=kind, target=keeper, what=what,
                               why="The library adds public names.", config=False, requester=keeper, source="morty")
        if mode is Approval.WITHDRAWN:
            the_list.withdraw_ask(keeper, item.id, ask.ask_id, "Use a different name.", caller=self.keeper)
        if mode is Approval.NO_STUDIO_RECORD:
            _ = the_list.give_go(keeper, item.id, ask.ask_id, "0" * 32, source="nate")
        if mode in (Approval.STUDIO, Approval.OTHER_ASK):
            token = list_page.signed_token(list_page.form_secret(self.review_root), keeper, item.id,
                                           go_ledger.token_prefix(ask.ask_id))
            fields = urlencode({"keeper": keeper, "id": item.id, "ask": ask.ask_id, "token": token,
                                "page": "/console/list.html"})
            go_id, _ = list_page.save_go(self.review_root, self.review_root, fields, "192.0.2.2")
            return go_id
        return ""

    def test_promotions_require_approval_for_new_public_names(self) -> None:
        cases = (
            PromotionCase("Nate approved the name", "pub fn approved() {}\n", approval=Approval.STUDIO,
                          ask_words="Approve `sample fn approved`."),
            PromotionCase("no Approval ask", "pub fn missing() {}\n", ("sample fn missing",)),
            PromotionCase("stop message tells the caller how to request approval", "pub fn request() {}\n",
                          ("sample fn request",),
                          stop_text="Ask the producer of the item to open an Approval ask that names each item."),
            PromotionCase("open Approval ask", "pub fn pending() {}\n", ("sample fn pending",),
                          approval=Approval.OPEN, ask_words="Approve `sample fn pending`."),
            PromotionCase("withdrawn Approval ask", "pub fn withdrawn() {}\n", ("sample fn withdrawn",),
                          approval=Approval.WITHDRAWN, ask_words="Approve `sample fn withdrawn`."),
            PromotionCase("other kind of ask", "pub fn other_ask() {}\n", ("sample fn other_ask",),
                          approval=Approval.OTHER_ASK, ask_words="Run `sample fn other_ask`."),
            PromotionCase("Go without a Studio record", "pub fn no_studio() {}\n", ("sample fn no_studio",),
                          approval=Approval.NO_STUDIO_RECORD, ask_words="Approve `sample fn no_studio`."),
            PromotionCase("restricted visibility", "mod inner { pub(crate) fn to_crate() {}\n" +
                          "pub(super) struct Up; pub(in crate::inner) const LOCAL: i32 = 0; }"),
            PromotionCase("byte order mark", "\ufeffpub fn first() {}\r\n", ("sample fn first",)),
            PromotionCase("public tuple field with a tuple type",
                          "struct Other;\nstruct Pair(pub(crate::Other, u32), pub(crate) u32);\n",
                          ("sample field Pair::0",)),
            PromotionCase("parenthesized inherent impl",
                          "struct Owner<T>(T);\nimpl<T> ((crate::Owner<T>)) { pub fn run(&self) {} }\n",
                          ("sample method Owner::run",),
                          before={_LIB: "struct Owner<T>(T);\nimpl<T> ((crate::Owner<T>)) { fn run(&self) {} }\n"}),
            PromotionCase("underscore re-export", "mod hidden { pub trait Extension {} }\n" +
                          "pub use hidden::{Extension as _};\n",
                          before={_LIB: "mod hidden { pub trait Extension {} }\n"}),
            PromotionCase("module and grouped re-export", "pub mod visible {}\nmod hidden { pub struct T; }\n" +
                          "pub use hidden::{\n    T as Alias,\n};\n",
                          ("sample mod visible", "sample struct T", "sample use Alias")),
            PromotionCase("Studio approval covers a same-name re-export",
                          "mod hidden { pub struct Exported; }\npub use hidden::Exported;\n",
                          approval=Approval.STUDIO, ask_words="Approve `sample struct Exported`."),
            PromotionCase("a re-export with no declaration approval still waits",
                          "mod hidden { pub struct Allowed; pub struct Unapproved; }\n" +
                          "pub use hidden::{Allowed, Unapproved};\n",
                          ("sample use Unapproved",),
                          before={_LIB: "mod hidden { pub struct Allowed; pub struct Unapproved; }\n"},
                          approval=Approval.STUDIO, ask_words="Approve `sample struct Allowed`."),
            PromotionCase("a declaration approval in another crate does not cover the re-export",
                          "pub use other::Remote;\nmod hidden { pub struct Local; }\npub use hidden::Local;\n",
                          ("sample use Remote",),
                          before={f"{_CRATE}/Cargo.toml": '[package]\nname = "sample"\n[dependencies]\n' +
                                  'other = { path = "../other" }\n',
                                  "crates/other/Cargo.toml": '[package]\nname = "other"\n',
                                  "crates/other/src/lib.rs": "pub struct Remote;\n"},
                          approval=Approval.STUDIO,
                          ask_words="Approve `other struct Remote` and `sample struct Local`."),
            PromotionCase("test builds", '#[cfg(test)]\npub fn test_only() {}\n' +
                          '#[cfg(any(test, feature = "test"))]\nmod test_code { pub type TestType = i32; }\n',
                          ("sample fn test_only",)),
            PromotionCase("a public item in a private module with no pub use",
                          "mod hidden { pub struct Secret; pub fn helper() {} struct Inner { pub size: i32 } }\n"),
            PromotionCase("a public item in a private module file with no pub use", "pub fn helper() {}\n",
                          before={_LIB: "mod inner;\n", _INNER: ""}, source_file=_INNER),
            PromotionCase("a pub use still finds a new item of a private module",
                          "pub struct Shown;\npub struct Unshown;\n",
                          ("sample struct Shown",),
                          before={_LIB: "mod inner;\npub use inner::Shown;\n", _INNER: ""},
                          source_file=_INNER),
            PromotionCase("a glob pub use exposes the private module", "pub struct Shown;\n",
                          ("sample struct Shown",),
                          before={_LIB: "mod inner;\npub use self::inner::*;\n", _INNER: ""},
                          source_file=_INNER),
            PromotionCase("a public module path stays reachable",
                          "mod nested { pub fn unseen() {} }\npub fn seen() {}\n", ("sample fn seen",),
                          before={_LIB: "pub mod inner;\n", _INNER: ""}, source_file=_INNER),
            PromotionCase("an impl in a private module adds a method to a public type",
                          "impl crate::Widget { pub fn grow(&self) {} pub const MAX: u8 = 1; }\n" +
                          "impl Hidden { pub fn hide(&self) {} }\nstruct Hidden;\n",
                          ("sample const MAX", "sample method Widget::grow"),
                          before={_LIB: "pub struct Widget;\nmod inner;\n", _INNER: ""},
                          source_file=_INNER),
            PromotionCase("a cdylib with no Rust crate type has no public items",
                          "pub mod api { pub fn call() {} }\npub fn entry() {}\n",
                          manifest_extra='[lib]\ncrate-type = ["cdylib"]\n'),
            PromotionCase("a cdylib that is also a Rust library keeps its public items", "pub fn entry() {}\n",
                          ("sample fn entry",), manifest_extra='[lib]\ncrate-type = ["cdylib", "rlib"]\n'),
            PromotionCase("binary-only crate", "pub fn binary_helper() {}\nfn main() {}\n",
                          source_file=f"{_CRATE}/src/runner.rs", autolib=False),
            PromotionCase("move in the same crate", "pub struct Moved;\n",
                          before={_LIB: "pub struct Moved;\n", f"{_CRATE}/src/position.rs": ""},
                          after={_LIB: "mod position;\n"}, source_file=f"{_CRATE}/src/position.rs"),
            PromotionCase("signature change", "pub fn signature(_: u8) -> u8 { 0 }\n",
                          before={_LIB: "pub fn signature() {}\n"}),
            PromotionCase("Error rename", "pub enum LayoutError { Invalid }\n",
                          before={_LIB: "pub enum BadLayout { Invalid }\n"}),
            PromotionCase("error enum variant and macro body",
                          "pub enum ExistingError { Invalid, Missing }\n" +
                          "macro_rules! make { () => { pub struct Generated; } }\n",
                          before={_LIB: "pub enum ExistingError { Invalid }\n"}),
            PromotionCase("start approval", "mod hidden { pub struct FineAdjustmentChanged; }\n" +
                          "pub use hidden::FineAdjustmentChanged;\n", package="hana-diegetic"),
            PromotionCase("parents distinguish public fields and methods",
                          "pub struct First { pub size: i32 }\npub struct Second { pub size: i32 }\n" +
                          "impl First { pub fn resize(&self) {} }\n" +
                          "impl Second { pub\n const fn resize(&self) {} }\n",
                          ("sample field Second::size", "sample method Second::resize"),
                          before={_LIB: "pub struct First { pub size: i32 }\npub struct Second { size: i32 }\n" +
                                  "impl First { pub fn resize(&self) {} }\n" +
                                  "impl Second { fn resize(&self) {} }\n"}),
            PromotionCase("parent in the Studio ask",
                          "struct Parent(#[allow(dead_code)] pub i64);\nimpl Parent { pub fn run() {} }\n",
                          approval=Approval.STUDIO,
                          ask_words="Approve `sample field Parent::0` and `sample method Parent::run`."),
            PromotionCase("move across crates needs approval", "pub struct Across;\n", ("sample struct Across",),
                          before={f"crates/other/Cargo.toml": '[package]\nname = "other"\n',
                                  "crates/other/src/lib.rs": "pub struct Across;\n"},
                          after={"crates/other/src/lib.rs": ""}),
        )
        launch = fork_approval_reader()
        for case in cases:
            with self.subTest(case=case.title):
                if case.approval is not Approval.NO_ASK:
                    _ = self.ask(case.approval, case.ask_words)
                manifest = f'[package]\nname = "{case.package}"\n' + case.manifest_extra
                if not case.autolib:
                    manifest += 'autolib = false\n[[bin]]\nname = "runner"\npath = "src/runner.rs"\n'
                base = self.commit({f"{_CRATE}/Cargo.toml": manifest, _LIB: "", **case.before})
                tip = self.commit({case.source_file: case.source, **case.after})
                # The first case also checks the real shim and a cold interpreter.
                if case is cases[0]:
                    result = self.check(base, tip)
                else:
                    with patch.object(subprocess, "run", new=launch):
                        result = self.check(base, tip)
                if case.waiting:
                    self.assertIsInstance(result, public_items.WaitingPromotion)
                    assert isinstance(result, public_items.WaitingPromotion)
                    self.assertEqual(tuple(item.name.text() for item in result.items), case.waiting)
                    self.assertIn(case.source_file, result.message())
                    if case.stop_text:
                        self.assertIn(case.stop_text, result.message())
                else:
                    self.assertIsInstance(result, public_items.ApprovedPromotion)

    def test_reads_studio_approvals_from_the_promotion_code_checkout(self) -> None:
        # The other checkout has a Python shim but lacks the Studio approval module.
        _ = self.write(self.repo / "scripts/lib/py", "")
        base = self.commit({f"{_CRATE}/Cargo.toml": '[package]\nname = "sample"\n', _LIB: ""})
        tip = self.commit({_LIB: "pub fn approved() {}\n"})
        _ = self.ask(Approval.STUDIO, "Approve `sample fn approved`.")

        with chdir(self.repo), patch.dict(os.environ, {"VERIFY_PY_ENTRY": "", "VERIFY_SCRIPT_PIN": ""}):
            self.assertIsInstance(self.check(base, tip), public_items.ApprovedPromotion)

    def test_resolves_relative_review_root_from_caller_directory(self) -> None:
        base = self.commit({f"{_CRATE}/Cargo.toml": '[package]\nname = "sample"\n', _LIB: ""})
        tip = self.commit({_LIB: "pub fn approved() {}\n"})
        _ = self.ask(Approval.STUDIO, "Approve `sample fn approved`.")

        with chdir(self.root), patch.dict(os.environ, {"REVIEW_LINKS_ROOT": "reviews"}):
            self.assertIsInstance(self.check(base, tip), public_items.ApprovedPromotion)

    def test_resolves_configured_review_directory_from_caller_directory(self) -> None:
        _ = write_config_fixture(self.root / "config/change_review.conf", "review_links_directory=reviews\n")
        base = self.commit({f"{_CRATE}/Cargo.toml": '[package]\nname = "sample"\n', _LIB: ""})
        tip = self.commit({_LIB: "pub fn approved() {}\n"})
        _ = self.ask(Approval.STUDIO, "Approve `sample fn approved`.")

        with chdir(self.root), patch.dict(os.environ, {"REVIEW_LINKS_ROOT": ""}):
            self.assertIsInstance(self.check(base, tip), public_items.ApprovedPromotion)

    def test_reads_edited_start_approvals_and_checks_origin_push_urls_for_hana_main(self) -> None:
        base = self.commit({f"{_CRATE}/Cargo.toml": '[package]\nname = "sample"\n', _LIB: ""})
        tip = self.commit({_LIB: "pub fn missing() {}\n"})
        approval = '\n[[approved]]\ncrate = "sample"\nkind = "fn"\nname = "missing"\n'
        changed = self.write(self.root / "start.toml", public_items.START_FILE.read_text() + approval)
        with patch.object(public_items, "START_FILE", changed):
            self.assertIsInstance(self.check(base, tip), public_items.ApprovedPromotion)
            self.assertIsInstance(self.check(base, tip, "refs/heads/feature"), public_items.OutsideHanaMain)
            _ = self.git("remote", "set-url", "origin", "https://github.com/hanallc/another.git")
            self.assertIsInstance(self.check(base, tip), public_items.OutsideHanaMain)
        with self.subTest("Hana is one of the origin push URLs"):
            _ = self.git("remote", "set-url", "--add", "--push", "origin", "https://github.com/hanallc/another.git")
            _ = self.git("remote", "set-url", "--add", "--push", "origin", _HANA)
            result = self.check(base, tip)
            self.assertIsInstance(result, public_items.WaitingPromotion)
            assert isinstance(result, public_items.WaitingPromotion)
            self.assertEqual(tuple(item.name.text() for item in result.items), ("sample fn missing",))

    def test_measure_fifty_commits_and_one_answered_ask(self) -> None:
        base = self.commit({f"{_CRATE}/Cargo.toml": '[package]\nname = "sample"\n',
                            _LIB: "mod layout;\nmod color;\nmod input;\npub fn ready() {}\n"})
        tip = base
        for index in range(50):
            module = ("layout", "color", "input")[index % 3]
            tip = self.commit({f"{_CRATE}/src/{module}.rs": f"const SAMPLE: i32 = {index};\n"})
        with patch.object(self, "git", wraps=self.git) as git, \
                patch.object(public_items, "read_blobs", wraps=public_items.read_blobs) as blobs:
            start = perf_counter()
            result = self.check(base, tip)
            check_time = perf_counter() - start
        self.assertIsInstance(result, public_items.ApprovedPromotion)
        calls = cast(list[tuple[tuple[str, ...], dict[str, object]]], git.call_args_list)
        commands = [args[1] if args[0] == "--no-replace-objects" else args[0] for args, _ in calls]
        self.assertEqual(commands.count("diff-tree"), 1)
        self.assertNotIn("cat-file", commands)
        self.assertEqual(blobs.call_count, 2)

        go_id = self.ask(Approval.STUDIO, "Approve `sample fn measured`.")
        start = perf_counter()
        found = go_ledger.closed_ask(go_ledger.read(self.review_root, go_id))
        read_time = perf_counter() - start
        assert found is not None
        _, item, ask = found
        self.assertIn(list_records.GoGiven(ask), [change.what for change in item.log])
        print(f"50-commit check took {check_time:.4f} s. Studio ledger and one answered List ask took {read_time:.4f} s.")
