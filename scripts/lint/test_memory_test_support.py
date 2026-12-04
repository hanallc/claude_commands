"""Check complete configuration fixtures and successive value changes."""

from collections.abc import Callable
import math
import os
from pathlib import Path
import subprocess
import tempfile
from typing import cast
import unittest
from unittest import mock

from scripts.lib import build_folders, conf, conf_fixture
from scripts.lib.registry_rows import registry_path, values as registry_values
from scripts.lint import memory_test_support
from scripts.lint.memory_test_support import (
    ADMISSION_CONFIG_FIXTURE, ConfigFixtureRefused, FixtureConfigValues, commit_config_fixture, config_environment,
    copy_config_file_fixture, copy_config_fixture, fixture_config_lines, write_config_fixture,
)
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


class ConfigFixtureTests(unittest.TestCase):
    def test_config_environment_clears_an_inherited_registry_pin(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            caller_registry = "/home/worker/.claude/config/models.conf"
            with mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": caller_registry}):
                fixture_environment = {**os.environ, **config_environment(folder)}
                self.assertFalse(fixture_environment.get("MODELS_CONFIG_FILE"))
                self.assertEqual(registry_path(fixture_environment), folder / "models.conf")
                self.assertEqual(os.environ["MODELS_CONFIG_FILE"], caller_registry)

    def test_copy_omits_an_unpinned_word(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            templates = root / "templates"
            templates.mkdir()
            source = templates / "template.conf"
            _ = source.write_text("# one of: on, off\nunpinned=on\n# whole: 1..\nnumber=3\n")
            fixture = copy_config_fixture(templates, root / "fixtures") / source.name
            self.assertNotIn("unpinned", fixture.read_text())
            self.assertEqual(conf.read(fixture).whole("number"), 4)
            with self.assertRaisesRegex(conf.Unusable, "key is missing"):
                _ = conf.read(fixture).text("unpinned")

    def test_copy_uses_the_word_pin_in_place_of_the_live_value(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "mac_test.conf"
            _ = source.write_text("# one of: on, off\noffload=off\noffload=off # duplicate\n")
            fixture = copy_config_file_fixture(source, root / "fixture.conf")
            self.assertIn("# one of: on, off\noffload=on\n", fixture.read_text())
            self.assertNotIn("offload=off", fixture.read_text())
            self.assertEqual(conf.read(fixture).text("offload"), "on")

    def test_copy_applies_fixture_settings_to_nested_config_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            templates = root / "templates"
            nested = templates / "subdir" / "child"
            nested.mkdir(parents=True)
            _ = (nested / "mac_test.conf").write_text(
                "# one of: on, off\noffload=off\nunpinned=live\n# whole: 1..\ncount=3\n")
            _ = (nested / "note.txt").write_text("unpinned=live\n")

            fixture = copy_config_fixture(templates, root / "fixtures") / nested.relative_to(templates)
            settings = conf.read(fixture / "mac_test.conf")
            self.assertEqual(settings.text("offload"), "on")
            self.assertEqual(settings.whole("count"), 4)
            with self.assertRaisesRegex(conf.Unusable, "key is missing"):
                _ = settings.text("unpinned")
            self.assertEqual((fixture / "note.txt").read_text(), "unpinned=live\n")

    def test_partial_config_keeps_values_and_receives_committed_defaults_and_limits(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            template = root / "template.conf"
            _ = template.write_text(
                "# whole: 1..\nmax_fix_attempts=3\n"
                + "# whole: 1..\nmax_reopens=3\n"
                + "# whole: 1..4\ncount=4\n"
                + "# whole: 2..2\nfixed=2\n"
                + "# range: 0..10\ntimeout=9\n"
                + "# range: 0..0.5\nretry=0\n"
                + "# one of: 1, 2\nmode=1\n"
                + "unbounded=7\n")
            path = root / "direct.conf"
            _ = path.write_text("max_fix_attempts=17\nfixture_only=kept\n")
            with mock.patch("scripts.lint.memory_test_support._template", return_value=template):
                _ = write_config_fixture(path, "max_reopens=19\n")
                _ = write_config_fixture(path)
            text = path.read_text()

            sectioned = root / "sectioned.conf"
            _ = sectioned.write_text(
                "[compact_windows]\nshowrunner=283800\n"
                + "[production.claude]\nshowrunner=opus:high\n"
                + "[production.claude]\nshowrunner=haiku:low\n")
            first = fixture_config_lines(sectioned, "", "[production.claude]\nshowrunner=sonnet:high\n"
                                         + "[producer_defaults]\nmodel=claude:opus:high\n")
            merged = fixture_config_lines(sectioned, "\n".join(first), "")
            self.assertEqual(registry_values("\n".join(merged)), {
                ("compact_windows", "showrunner"): "283800",
                ("production.claude", "showrunner"): "sonnet:high",
                ("producer_defaults", "model"): "claude:opus:high",
            })
        expected = {
            "max_fix_attempts": "17", "max_reopens": "19", "fixture_only": "kept",
            "count": "3", "fixed": "2", "timeout": "4.5", "retry": "0.25", "mode": "1", "unbounded": "7",
        }
        actual = dict(line.split("=", 1) for line in text.splitlines()
                      if "=" in line and not line.startswith("#"))
        self.assertEqual(actual, expected)
        self.assertIn("# whole: 1..\nmax_fix_attempts=17\n", text)
        self.assertIn("# test config shift: 4 3\n# whole: 1..4\ncount=3\n", text)

    def test_config_environment_shifts_unpinned_values_and_uses_short_deadlines(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            committed = root / "committed"
            committed.mkdir()
            _ = (committed / "copies.conf").write_text(
                "# range: 1..\ngit_timeout_seconds=600\n# whole: 1..\nfixture_count=4\n")
            _ = (committed / "build_admission.conf").write_text("# range: 0..\nmin_pass_gap_seconds=0.25\n")
            private = root / "private"
            def template(name: str) -> Path:
                return committed / name

            with mock.patch("scripts.lint.memory_test_support._template", side_effect=template):
                _ = config_environment(private)
            settings = conf.read(private / "copies.conf")
            self.assertEqual(settings.whole("fixture_count"), 5)
            self.assertEqual(settings.number("git_timeout_seconds"), 30)
            self.assertEqual(conf.read(private / "build_admission.conf").number("min_pass_gap_seconds"), 0)
            self.assertIn("# test config shift: 4 5", (private / "copies.conf").read_text())
            self.assertNotIn("# test config shift: 600", (private / "copies.conf").read_text())

    def test_config_environment_writes_each_committed_template_as_its_uncached_merge(self) -> None:
        template = cast(Callable[[str], Path], getattr(memory_test_support, "_template"))
        committed = {source.name for source in template("build_targets.conf").parent.glob("*.conf")}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = root / "first", root / "second"
            _ = config_environment(first)
            _ = config_environment(second)
            names = sorted(path.name for path in first.iterdir())
            self.assertEqual(set(names), committed | {ADMISSION_CONFIG_FIXTURE.name})
            for name in names:
                source = template(name)
                expected = "\n".join(conf_fixture.config_lines(
                    name, source.read_text(encoding="utf-8"), settings=conf.settings, decimal=conf.decimal,
                    explicit=source == ADMISSION_CONFIG_FIXTURE)) + "\n"
                with self.subTest(name=name):
                    first_text = (first / name).read_text(encoding="utf-8")
                    second_text = (second / name).read_text(encoding="utf-8")
                    if name == "build_folders.conf":
                        for folder, actual in ((first, first_text), (second, second_text)):
                            reference = root / "reference" / name
                            reference.parent.mkdir(exist_ok=True)
                            _ = reference.write_text(expected, encoding="utf-8")
                            memory_test_support.write_private_build_roots(reference, folder.resolve() / "build")
                            self.assertEqual(actual, reference.read_text(encoding="utf-8"))
                        self.assertEqual(second_text.replace(str(second.resolve()), str(first.resolve())), first_text)
                    else:
                        self.assertEqual(first_text, expected)
                        self.assertEqual(second_text, first_text)

    def test_config_environment_reads_a_changed_template_and_folder_again(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            committed = root / "committed"
            committed.mkdir()
            source = committed / "copies.conf"
            _ = source.write_text("# whole: 1..\nfixture_count=4\n")

            def template(name: str) -> Path:
                return committed / name

            def settle(path: Path, seconds: int) -> None:
                # A fixed timestamp per state keeps the check apart from the coarse file clock.
                os.utime(path, ns=(seconds * 10**9, seconds * 10**9))

            settle(source, 1)
            settle(committed, 1)
            # With no settle time, the first state of each file is kept, so only a changed state reads it again.
            with (mock.patch.object(memory_test_support, "_template", side_effect=template),
                  mock.patch.object(memory_test_support, "_SETTLED_TEMPLATE_NS", 0)):
                _ = config_environment(root / "before")
                _ = source.write_text("# whole: 1..\nfixture_count=40\n")
                _ = (committed / "lint.conf").write_text("# whole: 1..\nlimit=7\n")
                settle(source, 2)
                settle(committed, 2)
                _ = config_environment(root / "after")
            self.assertEqual(conf.read(root / "before" / "copies.conf").whole("fixture_count"), 5)
            self.assertFalse((root / "before" / "lint.conf").exists())
            self.assertEqual(conf.read(root / "after" / "copies.conf").whole("fixture_count"), 41)
            self.assertEqual(conf.read(root / "after" / "lint.conf").whole("limit"), 8)

    def test_config_environment_reads_again_a_template_changed_within_one_file_clock_tick(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            committed = root / "committed"
            committed.mkdir()
            source = committed / "copies.conf"
            _ = source.write_text("# whole: 1..\nfixture_count=4\n")
            before = source.stat()

            def template(name: str) -> Path:
                return committed / name

            with mock.patch.object(memory_test_support, "_template", side_effect=template):
                _ = config_environment(root / "before")
                # The same size and the same timestamp: only the recent change time shows the new text.
                _ = source.write_text("# whole: 1..\nfixture_count=7\n")
                os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
                self.assertEqual(source.stat().st_size, before.st_size)
                # A recent change time keeps the template out of the process cache, whatever the rest of its state.
                settled_state = cast(Callable[[Path], object], getattr(memory_test_support, "_settled_state"))
                self.assertIsNone(settled_state(source))
                _ = config_environment(root / "after")
            self.assertEqual(conf.read(root / "before" / "copies.conf").whole("fixture_count"), 5)
            self.assertEqual(conf.read(root / "after" / "copies.conf").whole("fixture_count"), 8)

    def test_config_environment_sets_a_private_build_root_for_every_host(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for values in FixtureConfigValues:
                root = Path(directory).resolve() / values.name
                environment = config_environment(root, values=values)
                config = Path(environment["CONF_DIR"]) / "build_folders.conf"
                settings = conf.read(config)
                hosts = [key.removeprefix("roots.build.") for key in conf.settings(config.read_text())
                         if key.startswith("roots.build.")]
                self.assertIn("natedev", hosts)
                for host in ("fixture-host", *hosts):
                    with self.subTest(values=values, host=host), mock.patch.object(
                        conf, "local_host_key_name", return_value=host,
                    ):
                        self.assertEqual(build_folders.build_root(settings=settings), root / "build")

    def test_config_environment_replaces_preexisting_live_build_roots(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            path = root / "build_folders.conf"
            _ = path.write_bytes(b"roots.build=/build\nroots.build.natedev=/build/other\nroots.gate=/tmp/fixture\n")
            _ = config_environment(root)
            self.assertEqual(
                path.read_text(),
                f"roots.build={root}/build\nroots.build.natedev={root}/build\nroots.gate=/tmp/fixture\n",
            )
            _ = path.write_text("roots.build.natedev=/build\n")
            _ = config_environment(root)
            self.assertEqual(path.read_text(), f"roots.build.natedev={root}/build\nroots.build={root}/build\n")

    def test_config_environment_clears_numeric_limits_from_build_root_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            config = root / "build_folders.conf"
            _ = config.write_text(
                "# whole: 1..\nnames.suffix_length=8\n"
                + "# test config shift: 8 9\n# whole: 1..\nroots.build=/build\n"
                + "# whole: 1..\nroots.build.natedev=/build\n"
            )
            _ = config_environment(root)
            settings = conf.read(config)
            self.assertEqual(settings.whole("names.suffix_length"), 8)
            with mock.patch.object(conf, "local_host_key_name", return_value="natedev"):
                self.assertEqual(settings.text("roots.build"), str(root / "build"))
            with mock.patch.object(conf, "local_host_key_name", return_value="fixture-host"):
                self.assertEqual(settings.text("roots.build"), str(root / "build"))

    def test_private_copy_config_does_not_apply_the_suffix_limit_to_the_build_root(self) -> None:
        from scripts.lib.build_copies_test_support import private_copy_config

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            configuration = root / "config"
            configuration.mkdir()
            _ = (configuration / "build_folders.conf").write_text(
                "# whole: 1..\nnames.suffix_length=8\nroots.build=/build\nroots.build.natedev=/build\n"
            )
            private = private_copy_config(root)
            settings = conf.read(private.settings)
            self.assertEqual(settings.whole("names.suffix_length"), 8)
            for host in ("natedev", "fixture-host"):
                with self.subTest(host=host), mock.patch.object(conf, "local_host_key_name", return_value=host):
                    self.assertEqual(settings.text("roots.build"), str(root / "build"))

    def test_config_environment_preserves_build_roots_inside_the_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            configuration = root / "configuration"
            _ = config_environment(configuration)
            settings = configuration / "build_folders.conf"
            build_root = root / "copy-pool"
            memory_test_support.write_private_build_roots(settings, build_root)
            before = settings.read_bytes()
            _ = config_environment(configuration)
            self.assertEqual(settings.read_bytes(), before)
            self.assertEqual(conf.read(settings).text("roots.build"), str(build_root))

    def test_config_environment_refuses_a_directory_outside_the_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            inherited = Path(directory)
            config = inherited / "build_folders.conf"
            original = b"roots.build=/build\n"
            _ = config.write_bytes(original)
            with (mock.patch.dict(os.environ, {"CONF_DIR": str(inherited)}),
                  mock.patch.object(os, "geteuid", return_value=-1),
                  mock.patch("scripts.lint.memory_test_support._template",
                             side_effect=AssertionError("Do not read templates for a refused directory"))):
                with self.assertRaises(ConfigFixtureRefused):
                    _ = config_environment(inherited)
            self.assertEqual(config.read_bytes(), original)
            self.assertEqual(list(inherited.iterdir()), [config])

    def test_decimal_shift_uses_high_midpoint_when_only_high_side_has_room(self) -> None:
        setting = conf.Setting("4", "# range: 4..4.5", 0)
        self.assertEqual(conf_fixture.shifted_number(setting, conf.decimal), "4.25")

    def test_narrow_decimal_range_uses_an_endpoint_or_an_adjacent_float(self) -> None:
        narrow = conf.Setting("1", "# range: 1..1.0000000000000002", 0)
        smallest = conf.Setting("5e-324", "# range: 5e-324..", 0)
        self.assertEqual(conf_fixture.shifted_number(narrow, conf.decimal), "1.0000000000000002")
        self.assertEqual(float(conf_fixture.shifted_number(smallest, conf.decimal)),
                         math.nextafter(float(smallest.value), math.inf))

    def test_successive_overrides_keep_prior_values_and_allow_an_explicit_empty_value(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lint.conf"
            _ = write_config_fixture(path, "sweep_ci_targets=/private/ci\nfixture_only=first\n")
            _ = write_config_fixture(path, "sweep_floor_roots=/private/root\nfixture_only=\n")
            text = path.read_text()
        self.assertIn("sweep_ci_targets=/private/ci\n", text)
        self.assertIn("sweep_floor_roots=/private/root\n", text)
        self.assertIn("fixture_only=\n", text)
        self.assertNotIn("fixture_only=first\n", text)

    def test_named_template_completes_an_existing_alternate_config(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "private-mac.conf"
            _ = path.write_text("host=private-host\n")
            _ = write_config_fixture(path, "offload=on\n", template="mac_test")
            text = path.read_text()
        self.assertIn("host=private-host\n", text)
        self.assertIn("offload=on\n", text)
        self.assertIn("leftover_timeout_s=", text)

    def test_existing_and_explicit_limits_follow_their_values(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "aws_target.conf"
            _ = path.write_text("# range: 0..\nfixed_usd_per_month=0\n")
            _ = write_config_fixture(path, "kinds=test,doc\n# whole: 0..\nslots=0\n")
            _ = write_config_fixture(path, "offload=on\n")
            text = path.read_text()
        self.assertIn("# range: 0..\nfixed_usd_per_month=0\n", text)
        self.assertIn("# whole: 0..\nslots=0\n", text)
        self.assertIn("kinds=test,doc\n", text)


if __name__ == "__main__":
    _ = unittest.main()


def git(folder: Path, *arguments: str, environment: dict[str, str] | None = None) -> str:
    return subprocess.run(["git", "-C", str(folder), *arguments], check=True, capture_output=True, text=True,
                          env=environment if environment is not None else isolated_git_environment(),
                          timeout=TEST_HANG_GUARD_SECS).stdout.strip()


def isolated_git_environment() -> dict[str, str]:
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    return environment | {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def other_repository(root: Path) -> Path:
    repository = root / "other"
    repository.mkdir()
    _ = git(repository, "init", "-q")
    _ = git(repository, "-c", "user.name=Other", "-c", "user.email=other@example.invalid",
            "commit", "-q", "--allow-empty", "-m", "other start")
    return repository


class CommitConfigFixtureTests(unittest.TestCase):
    def test_a_caller_git_dir_never_receives_the_fixture_commit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            other = other_repository(root)
            head, config = git(other, "rev-parse", "HEAD"), (other / ".git/config").read_text()
            folder = root / "conf"
            folder.mkdir()
            path = folder / "build_admission.conf"
            _ = path.write_text("value=1\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other),
                                              "GIT_INDEX_FILE": str(other / ".git/index")}):
                commit_config_fixture(path)
            self.assertEqual(git(other, "rev-parse", "HEAD"), head)
            self.assertEqual((other / ".git/config").read_text(), config)
            self.assertEqual(git(folder, "log", "--format=%an %s"), "Config fixture known good configuration")
            self.assertEqual(git(folder, "ls-files"), "build_admission.conf")

    def test_a_folder_inside_a_repository_or_outside_the_temporary_root_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            other = other_repository(root)
            head = git(other, "rev-parse", "HEAD")
            inside = other / "conf"
            inside.mkdir()
            path = inside / "build_admission.conf"
            _ = path.write_text("value=1\n", encoding="utf-8")
            with self.assertRaisesRegex(ConfigFixtureRefused, "inside the git repository"):
                commit_config_fixture(path)
            self.assertEqual(git(other, "rev-parse", "HEAD"), head)
            self.assertEqual(git(other, "status", "--porcelain"), "?? conf/")
            outside = root / "outside"
            outside.mkdir()
            with mock.patch.object(tempfile, "gettempdir", return_value=str(root / "private")):
                with self.assertRaisesRegex(ConfigFixtureRefused, "not a private folder"):
                    commit_config_fixture(outside / "build_admission.conf")
            self.assertFalse((outside / ".git").exists())
            with self.assertRaisesRegex(ConfigFixtureRefused, "not a private folder"):
                commit_config_fixture(Path(tempfile.gettempdir()) / "build_admission.conf")

    def test_a_second_commit_in_the_same_folder_is_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "build_admission.conf"
            _ = path.write_text("value=1\n", encoding="utf-8")
            commit_config_fixture(path)
            _ = path.write_text("value=2\n", encoding="utf-8")
            commit_config_fixture(path)
            self.assertEqual(len(git(Path(directory), "log", "--format=%s").splitlines()), 2)

