"""The main checkout of a repo word comes from its main_checkout key, the claude alias, or ~/rust."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.lib import conf
from scripts.lib.git_test_support import fixture_git_environment
from scripts.worktree import worktree_records, worktrees

REPOSITORY_CONFIG = Path(__file__).resolve().parents[2] / "config/build_folders.conf"


class MainCheckoutPathTests(unittest.TestCase):
    root: Path = Path()
    checkout: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.checkout = self.root / "etc/nixos"
        self.write_config(f"main_checkout.nixos.fixturehost={self.checkout}")
        # clear=True drops an inherited GIT_DIR; COPIES_CONFIG would name the live copies config.
        environment = {name: value for name, value in fixture_git_environment(self.root).items()
                       if name != "COPIES_CONFIG"}
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            **environment, "CONF_DIR": str(self.root), "HOME": str(self.root)}, clear=True)))
        _ = cast(object, self.enterContext(mock.patch.object(conf, "local_host_key_name", return_value="otherhost")))

    def test_a_main_checkout_key_selects_the_folder_with_its_host_override(self) -> None:
        self.assertEqual(worktree_records.main_checkout_path("nixos"), self.root / "nixos")
        with mock.patch.object(conf, "local_host_key_name", return_value="fixturehost"):
            self.assertEqual(worktree_records.main_checkout_path("nixos"), self.checkout)
        self.assertEqual(worktree_records.main_checkout_path("claude"), self.root / ".claude")
        self.assertEqual(worktree_records.main_checkout_path("hana"), self.root / "rust/hana")

    def test_a_word_that_cannot_be_a_key_uses_the_rust_folder(self) -> None:
        self.assertEqual(worktree_records.main_checkout_path("nixos.fixturehost"),
                         self.root / "rust/nixos.fixturehost")
        self.assertEqual(worktree_records.main_checkout_path("NixOS"), self.root / "rust/NixOS")

    def test_main_checkout_uses_the_first_worktree_for_separate_git_storage(self) -> None:
        storage = self.root / "storage"
        _ = subprocess.run(["git", "init", "-q", "--separate-git-dir", str(storage), str(self.checkout)],
                           check=True, capture_output=True)
        self.assertEqual(worktree_records.main_checkout(self.checkout), storage)

    def make_linked_checkout(self) -> Path:
        self.make_checkout()
        linked = self.root / "side"
        _ = worktree_records.git(self.checkout, "commit", "--allow-empty", "-qm", "initial")
        _ = worktree_records.git(self.checkout, "worktree", "add", "-q", "--lock", str(linked))
        return linked

    def test_main_checkout_matches_the_first_git_worktree(self) -> None:
        linked = self.make_linked_checkout()
        separate = self.root / "separate"
        bare = self.root / "bare"
        _ = worktree_records.git(self.root, "init", "-q", "--separate-git-dir", "storage", str(separate))
        _ = worktree_records.git(self.root, "init", "-q", "--bare", str(bare))
        # Force the Git fallback for standard checkouts too.
        os.environ.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="color.ui", GIT_CONFIG_VALUE_0="false")
        for repo in (self.checkout, linked, separate, bare):
            with self.subTest(repo=repo):
                listing = worktree_records.git(repo, "worktree", "list", "--porcelain", "-z")
                first = listing.stdout.split("\0", 1)[0].removeprefix("worktree ")
                self.assertEqual(worktree_records.main_checkout(repo), Path(first).resolve())

    def fail_first_list(self, reason: str, *, remove_lock: bool) -> None:
        real_git = shutil.which("git")
        assert real_git
        wrapper = self.root / "git"
        _ = wrapper.write_text("""#!/usr/bin/env bash
if [[ $3 == worktree && $4 == list && ! -e $HOME/attempt ]]; then
    touch "$HOME/attempt"
    if [[ $REMOVE_LOCK == yes ]]; then
        rm "$2/.git/worktrees/side/locked" || exit 1
    fi
    echo "$REASON" >&2
    exit 128
fi
exec "$REAL_GIT" "$@"
""")
        wrapper.chmod(0o755)
        os.environ.update(PATH=f"{self.root}:{os.environ['PATH']}", REAL_GIT=real_git,
                          REMOVE_LOCK="yes" if remove_lock else "no", REASON=reason)

    lock_failure: str = "fatal: failed to read '.git/worktrees/side/locked': No such file or directory"

    def test_list_reads_again_when_the_lock_disappears(self) -> None:
        linked = self.make_linked_checkout()
        self.fail_first_list(self.lock_failure, remove_lock=True)
        self.assertEqual(worktree_records.worktree_branches(self.checkout), {self.checkout: "main", linked: "side"})
        self.assertFalse((self.checkout / ".git/worktrees/side/locked").exists())

    def test_list_preserves_the_failure_when_the_lock_remains(self) -> None:
        _ = self.make_linked_checkout()
        self.fail_first_list(self.lock_failure, remove_lock=False)
        with self.assertRaises(worktree_records.Refused) as caught:
            _ = worktree_records.worktree_branches(self.checkout)
        self.assertEqual(str(caught.exception), f"stderr: {self.lock_failure}")

    def test_list_preserves_other_git_failures(self) -> None:
        self.make_checkout()
        reason = "fatal: failed to read '.git/worktrees/side/HEAD': No such file or directory"
        self.fail_first_list(reason, remove_lock=False)
        with self.assertRaises(worktree_records.Refused) as caught:
            _ = worktree_records.worktree_branches(self.checkout)
        self.assertEqual(str(caught.exception), f"stderr: {reason}")

    def test_the_word_finds_a_main_checkout_outside_rust(self) -> None:
        self.make_checkout()
        with mock.patch.object(conf, "local_host_key_name", return_value="fixturehost"):
            self.assertEqual(worktree_records.main_checkout_for_word("nixos"), self.checkout)

    def test_migration_scans_each_configured_checkout_whose_origin_matches(self) -> None:
        self.make_checkout()
        self.write_config(f"main_checkout.nixos.fixturehost={self.checkout}",
                          f"main_checkout.hana.fixturehost={self.checkout}", "# one of: a b", "unrelated=bad")
        with mock.patch.object(conf, "local_host_key_name", return_value="fixturehost"):
            self.assertEqual(worktree_records.configured_main_checkouts(), (self.checkout,))
            self.assertIn(self.checkout, worktrees._migration_main_checkouts(self.root))  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(worktree_records.configured_main_checkouts(), ())

    def test_migration_skips_a_configured_checkout_with_an_upper_case_origin(self) -> None:
        self.make_checkout()
        _ = subprocess.run(["git", "-C", str(self.checkout), "remote", "set-url", "origin",
                            "git@github.com:hanallc/MixedCase.git"], check=True, capture_output=True)
        with mock.patch.object(conf, "local_host_key_name", return_value="fixturehost"):
            self.assertEqual(worktree_records.configured_main_checkouts(), ())

    def write_config(self, *lines: str) -> None:
        _ = (self.root / "build_folders.conf").write_text("\n".join((
            "repo_word.claude_commands=claude", "main_checkout.nixos=~/nixos", *lines, "")))

    def make_checkout(self) -> None:
        self.checkout.mkdir(parents=True)
        for command in (("init", "-q", "--initial-branch=main"),
                        ("remote", "add", "origin", "git@github.com:hanallc/nixos")):
            _ = subprocess.run(["git", "-C", str(self.checkout), *command], check=True, capture_output=True)

    def test_the_repository_config_names_the_nixos_checkout_of_each_machine(self) -> None:
        key = "main_checkout.nixos"
        values: dict[str, str] = {}
        for host in ("natedev", "nates-macbook-pro-2023"):
            with mock.patch.object(conf, "local_host_key_name", return_value=host):
                values[host] = conf.read(REPOSITORY_CONFIG).values(key)[key]
        self.assertEqual(values, {"natedev": "/etc/nixos", "nates-macbook-pro-2023": "~/nixos"})


if __name__ == "__main__":
    _ = unittest.main()
