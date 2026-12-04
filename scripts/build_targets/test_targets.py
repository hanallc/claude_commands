"""Read target configuration and temporary build coordination records."""

from __future__ import annotations


import io
import json
import os
import tempfile
import unittest
from dataclasses import FrozenInstanceError, is_dataclass
from contextlib import chdir, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, TypedDict, cast, override
from unittest import mock

from scripts.build_hold.owning_session import OwningSession
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, config_environment, write_config_fixture

from scripts.build_targets import build_targets, target_config, targets
from scripts.build_hold import build_hold
from scripts.build_hold import owning_session as session_owner
from scripts.buildlog import repository
from scripts.mac_test import mac_test
from scripts.lib import atomic_file
from scripts.lib import process_start as process_identity

from scripts.mac_test import claim_state, eligibility, offload


from scripts.build_hold.override_guard import require_checkout

require_checkout(Path(__file__))


SHIPPED_CONFIG = Path(__file__).resolve().parents[2] / "config" / "build_targets.conf"
NOW = datetime(2026, 10, 11, 21, 0, tzinfo=timezone.utc)
SINCE = datetime(2026, 10, 11, 20, 5, tzinfo=timezone.utc)
END = datetime(2026, 10, 11, 22, 5, tzinfo=timezone.utc)


def fixture_mac_mirror(worktree: Path, repository: str, key: str) -> claim_state.ResolvedMacMirror:
    """Give routing tests a mirror identity without Git commands."""
    fence = claim_state.mac_claim_stem(key)
    return claim_state.ResolvedMacMirror(key, repository, f"{fence}.json", fence, str(worktree))


HoldRecord = TypedDict(
    "HoldRecord",
    {"holder": str, "since": str, "for": str, "release_eta": str},
)


class ClaimRecord(TypedDict):
    claim_id: str
    episode: str
    attempt: str
    submitting_session: str
    pid: int
    proc_start: str
    what: str
    worktree: str
    since: str


class FreeMessageRecord(TypedDict):
    kind: Literal["not_needed"]


ActiveBlockRecord = TypedDict(
    "ActiveBlockRecord",
    {
        "version": int,
        "holder": str,
        "for": str,
        "since": str,
        "expires": str,
        "session": str,
        "showrunner": str,
        "state": Literal["active"],
        "ci": Literal["off_by_this_block"],
        "free_message": FreeMessageRecord,
    },
)


class IsolatedTargetTest(unittest.TestCase):
    root: Path = Path()
    holders: Path = Path()
    mac_state: Path = Path()
    settings: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.holders = self.root / "holders"
        self.mac_state = self.root / "mac-state"
        self.settings = self.root / "mac_test.conf"
        self.holders.mkdir()
        self.mac_state.mkdir()
        (self.root / "sessions").mkdir()
        _ = config_environment(self.root)
        _ = write_config_fixture(self.root / "build_targets.conf",
                                 "targets=mac,natedev\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n"
                                 + "kind.natedev=local\nplatform.natedev=linux\n")
        _ = write_config_fixture(self.settings, "host=test-mac\n", template="mac_test")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.root),
            "BUILD_HOLD_DIR": str(self.holders),
            "BUILDLOG_DIR": str(self.root / "buildlog"),
            "MAC_TEST_STATE_DIR": str(self.mac_state),
            "NOTIFIER_SESSIONS_DIR": str(self.root / "sessions"),
            "CLAUDE_CODE_SESSION_ID": "",
            "BUILD_HOLD_RELEASE_DIR": str(self.root / "release"),
            "STAFF_FILE": str(self.root / "staff.json"),
            "BUILDLOG_CALL_ID": "", "BUILDLOG_CALLER": "",
        })))
        _ = self.enterContext(mock.patch.object(build_hold, "record_hold_event"))
        home_config = self.root / ".claude/config"
        home_config.mkdir(parents=True)
        _ = config_environment(home_config)
        _ = (home_config / "mac_test.conf").write_text(self.settings.read_text())
        _ = self.enterContext(mock.patch.object(Path, "home", return_value=self.root))
        _ = self.enterContext(mock.patch(
            "subprocess.run", side_effect=AssertionError("State reads must stay local"),
        ))
        _ = self.enterContext(mock.patch(
            "subprocess.Popen", side_effect=AssertionError("State reads must stay local"),
        ))

    def write_config(self, content: str, name: str = "build_targets.conf") -> Path:
        path = self.root / name
        _ = path.write_text(content, encoding="utf-8")
        return path

    def write_holder(self, release: str = "unknown") -> None:
        record: HoldRecord = {
            "holder": "hana",
            "since": SINCE.isoformat(),
            "for": "render checks",
            "release_eta": release,
        }
        _ = (self.holders / "hana").write_text(json.dumps(record), encoding="utf-8")

    def write_block(self, expires: datetime = END) -> None:
        record: ActiveBlockRecord = {
            "version": 2,
            "holder": "hana",
            "for": "render checks",
            "since": SINCE.isoformat(),
            "expires": expires.isoformat(),
            "session": "hana-session",
            "showrunner": "build-followups",
            "state": "active",
            "ci": "off_by_this_block",
            "free_message": {"kind": "not_needed"},
        }
        _ = (self.mac_state / "block.json").write_text(json.dumps(record), encoding="utf-8")

    def write_claim(self, file_name: str = "run.json", what: str = "nextest hana", since: datetime = SINCE) -> None:
        record: ClaimRecord = {
            "claim_id": file_name, "episode": "fixture-episode", "attempt": "fixture-attempt",
            "submitting_session": "",
            "pid": 12345,
            "proc_start": "test-run-start",
            "what": what,
            "worktree": str(self.root / "hana"),
            "since": since.isoformat(),
        }
        path = self.mac_state / file_name
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps(record), encoding="utf-8")


class ConfigurationTests(IsolatedTargetTest):
    def test_relative_state_roots_use_the_working_directory(self) -> None:
        cwd = self.root.resolve()
        with chdir(cwd), mock.patch.dict(os.environ, {
            "BUILD_TARGETS_STATE_DIR": "target-state",
            "MAC_TEST_STATE_DIR": "mac-state",
        }):
            self.assertEqual(target_config.build_targets_state_root(), cwd / "target-state")
            self.assertEqual(target_config.ssh_target_state_directory("mac"), cwd / "mac-state")
            self.assertEqual(target_config.mac_linux_end_proof_journal(),
                             cwd / "target-state/mac-linux/end-proofs.jsonl")

    def test_removed_builder_cannot_register_by_name_or_settings(self) -> None:
        registry = self.root / 'removed-target.conf'
        for name, filename in (('aws', 'custom.conf'), ('builder', 'aws_target.conf')):
            with self.subTest(name=name, filename=filename):
                _ = (self.root / filename).write_text('')
                _ = registry.write_text(f'targets={name}\nkind.{name}=ssh\nplatform.{name}=linux\nsettings.{name}={filename}\n')
                with self.assertRaisesRegex(targets.ConfigError, 'permanent AWS builder was removed'):
                    _ = targets.read_targets(registry)


    def test_fixture_config_reads_mac_then_natedev(self) -> None:
        self.assertEqual(targets.read_targets(self.root / "build_targets.conf"), (
            targets.SshTarget("mac", "macos", self.settings),
            targets.LocalTarget("natedev", "linux"),
        ))

    def test_pinned_targets_require_an_explicit_registry_lookup(self) -> None:
        gpu_settings = self.write_config("execution_transport=hana-gpu\n", "gpu.conf")
        config = self.write_config("targets=natedev\nkind.natedev=local\nplatform.natedev=linux\n"
            + "pinned_targets=hana-gpu\nkind.hana-gpu=ssh\nplatform.hana-gpu=linux\nsettings.hana-gpu=gpu.conf\n")
        local = targets.LocalTarget("natedev", "linux")
        gpu = targets.SshTarget("hana-gpu", "linux", gpu_settings)
        with (mock.patch.dict(os.environ, {"CONF_DIR": str(config.parent)}),
                target_config.command_configuration()):
            self.assertEqual(targets.read_targets(config), (local,))
            self.assertEqual(target_config.configured_ssh_target("hana-gpu"), gpu)
            self.assertEqual(targets.read_targets(config, target_name="hana-gpu"), (gpu,))
            self.assertEqual(targets.read_targets(config), (local,))

    def test_lookup_validates_only_the_requested_target(self) -> None:
        hana = self.write_config("execution_transport=hana-control\nhost=hana\n", "hana.conf")
        config = self.write_config("targets=hana-aws\nkind.hana-aws=ssh\nplatform.hana-aws=linux\n"
            + "settings.hana-aws=hana.conf\npinned_targets=hana-gpu\n"
            + "kind.hana-gpu=ssh\nplatform.hana-gpu=linux\nsettings.hana-gpu=missing.conf\n")
        with mock.patch.dict(os.environ, {"CONF_DIR": str(config.parent)}):
            self.assertEqual(target_config.configured_ssh_target("hana-aws"),
                             targets.SshTarget("hana-aws", "linux", hana))
            with self.assertRaisesRegex(targets.ConfigError, "settings.hana-gpu"):
                _ = target_config.configured_ssh_target("hana-gpu")
            _ = self.write_config("execution_transport=invalid\n", "missing.conf")
            self.assertEqual(target_config.configured_ssh_target("hana-aws").settings, hana)
            with self.assertRaisesRegex(targets.ConfigError, "execution_transport"):
                _ = target_config.read_execution_transport(target_config.configured_ssh_target("hana-gpu"))

    def test_malformed_pinned_list_does_not_block_hana_lookup(self) -> None:
        hana = self.write_config("execution_transport=hana-control\nhost=hana\n", "hana.conf")
        gpu = self.write_config("execution_transport=hana-gpu\n", "gpu.conf")
        for pinned in ("hana-gpu,", " , hana-gpu, hana-gpu ,hana-aws,"):
            with self.subTest(pinned=pinned):
                config = self.write_config("targets=hana-aws\nkind.hana-aws=ssh\nplatform.hana-aws=linux\n"
                    + f"settings.hana-aws=hana.conf\npinned_targets={pinned}\n"
                    + "kind.hana-gpu=ssh\nplatform.hana-gpu=linux\nsettings.hana-gpu=gpu.conf\n")
                with mock.patch.dict(os.environ, {"CONF_DIR": str(config.parent)}):
                    self.assertEqual(target_config.configured_ssh_target("hana-aws").settings, hana)
                    self.assertEqual(target_config.configured_ssh_target("hana-gpu").settings, gpu)

    def test_order_follows_targets_key(self) -> None:
        config = self.write_config(
            "targets=natedev,mac\n"
            + "kind.natedev=local\nplatform.natedev=linux\n"
            + "kind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n"
        )
        self.assertEqual(targets.read_targets(config), (
            targets.LocalTarget("natedev", "linux"),
            targets.SshTarget("mac", "macos", self.settings),
        ))

    def test_environment_selects_config_path(self) -> None:
        config = self.write_config("targets=fixture\nkind.fixture=local\nplatform.fixture=linux\n")
        with mock.patch.dict(os.environ, {"CONF_DIR": str(Path(config).parent)}):
            self.assertEqual(targets.read_targets(), (targets.LocalTarget("fixture", "linux"),))

    def test_local_target_is_the_one_local_entry(self) -> None:
        _ = self.write_config("targets=mac,home\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n"
                              + "kind.home=local\nplatform.home=linux\n")
        with mock.patch.dict(os.environ, {"CONF_DIR": str(self.root)}):
            self.assertEqual(build_targets.local_target(), targets.LocalTarget("home", "linux"))
        for content, count in (("targets=mac\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n", 0),
                               ("targets=one,two\nkind.one=local\nplatform.one=linux\n"
                                + "kind.two=local\nplatform.two=linux\n", 2)):
            with self.subTest(count=count):
                _ = self.write_config(content)
                with mock.patch.dict(os.environ, {"CONF_DIR": str(self.root)}):
                    with self.assertRaisesRegex(targets.ConfigError, f"expected one local target, found {count}"):
                        _ = build_targets.local_target()

    def test_explicit_path_wins_over_environment(self) -> None:
        config = self.write_config("targets=fixture\nkind.fixture=local\nplatform.fixture=linux\n")
        explicit = self.write_config("targets=natedev\nkind.natedev=local\nplatform.natedev=linux\n", "explicit.conf")
        with mock.patch.dict(os.environ, {"CONF_DIR": str(Path(config).parent)}):
            self.assertEqual(targets.read_targets(explicit), (targets.LocalTarget("natedev", "linux"),))

    def test_unknown_kind_names_its_key(self) -> None:
        config = self.write_config("targets=mac\nkind.mac=network\nplatform.mac=macos\n")
        with self.assertRaisesRegex(targets.ConfigError, r"kind\.mac"):
            _ = targets.read_targets(config)

    def test_missing_platform_names_its_key(self) -> None:
        config = self.write_config("targets=natedev\nkind.natedev=local\n")
        with self.assertRaisesRegex(targets.ConfigError, r"platform\.natedev"):
            _ = targets.read_targets(config)

    def test_missing_settings_key_names_its_key(self) -> None:
        config = self.write_config("targets=mac\nkind.mac=ssh\nplatform.mac=macos\n")
        with self.assertRaisesRegex(targets.ConfigError, r"settings\.mac"):
            _ = targets.read_targets(config)

    def test_missing_settings_file_names_its_key(self) -> None:
        config = self.write_config(
            "targets=mac\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=absent.conf\n"
        )
        with self.assertRaisesRegex(targets.ConfigError, r"settings\.mac"):
            _ = targets.read_targets(config)

    def test_relative_settings_resolve_from_config_directory(self) -> None:
        folder = self.root / "configuration"
        folder.mkdir()
        settings = folder / "remote.conf"
        _ = write_config_fixture(settings, "host=test-mac\n", template="mac_test")
        config = folder / "targets.conf"
        _ = config.write_text(
            "targets=mac\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=remote.conf\n",
            encoding="utf-8",
        )
        self.assertEqual(targets.read_targets(config), (targets.SshTarget("mac", "macos", settings),))

    def test_config_syntax_matches_existing_reader(self) -> None:
        config = self.write_config(
            "# targets in preferred order\n"
            + "[machines]\n"
            + "targets = natedev # local machine\n"
            + "kind.natedev = local\nkind.natedev = ssh\n"
            + "platform.natedev = linux\n"
        )
        self.assertEqual(targets.read_targets(config), (targets.LocalTarget("natedev", "linux"),))


class EligibilityTests(IsolatedTargetTest):
    @override
    def setUp(self) -> None:
        super().setUp()
        config = self.write_config(
            "targets=mac,natedev\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n"
            + "kind.natedev=local\nplatform.natedev=linux\n"
            + "enabled.mac=on\nlanes.mac.hana=1\nenabled.natedev=on\nlanes.natedev.hana=unlimited\n"
        )
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(Path(config).parent)})))
        _ = self.enterContext(mock.patch.object(eligibility, "repository_identity", return_value=eligibility.KnownRepository("hana")))

    def test_status_uses_the_command_local_eligibility_rule(self) -> None:
        local = targets.LocalTarget("natedev", "linux")
        mac = targets.SshTarget("mac", "macos", self.settings)
        excluded = targets.ExcludedTarget(local, "off")
        for configured in ((local,), (mac, local)):
            with (self.subTest(configured=configured), mock.patch.object(targets, "read_targets", return_value=configured),
                  mock.patch.object(build_targets, "local_command_eligibility", return_value=excluded) as decide):
                result = targets.target_eligibility(self.root, "hana", targets.LocalRequired("fixture local route"))
                self.assertEqual(result[-1], excluded)
                decide.assert_called_once_with(local, self.root)

    def test_eligibility_table_keeps_linux_and_excludes_each_mac_constraint(self) -> None:
        mac = targets.SshTarget("mac", "macos", self.settings)
        local = targets.LocalTarget("natedev", "linux")
        for settings, routing, expected in (
            ("linux_only.hana=\n", targets.AnyEligibleTarget(), targets.EligibleTarget(mac)),
            ("linux_only.other=\n", targets.AnyEligibleTarget(), targets.ExcludedTarget(mac, "repo")),
            ("linux_only.hana=other,hana\n", targets.AnyEligibleTarget(), targets.ExcludedTarget(mac, "linux_only")),
            ("linux_only.hana=other\n", targets.AnyEligibleTarget(), targets.EligibleTarget(mac)),
            ("", targets.LocalRequired("Linux sockets required"), targets.ExcludedTarget(mac, "Linux sockets required")),
        ):
            with self.subTest(settings=settings, routing=routing):
                _ = write_config_fixture(self.settings, settings, template="mac_test")
                _ = write_config_fixture(self.root / "build_targets.conf",
                                         f"lanes.mac.hana={0 if 'linux_only.other=' in settings else 1}\n")
                self.assertEqual(targets.target_eligibility(self.root, "hana", routing),
                                 (expected, targets.EligibleTarget(local)))

    def test_mac_table_uses_the_offload_linux_only_rule(self) -> None:
        for name, manifest in (("portable", 'name="portable"\nversion="0.1.0"\n'),
                               ("linux-part", 'name="linux-part"\nversion="0.1.0"\n')):
            (self.root / name).mkdir()
            _ = (self.root / name / "Cargo.toml").write_text("[package]\n" + manifest)
        _ = (self.root / "Cargo.toml").write_text('[workspace]\nmembers=["portable", "linux-part"]\n')
        _ = write_config_fixture(self.settings, "linux_only.hana=linux-part\n", template="mac_test")
        mac = targets.SshTarget("mac", "macos", self.settings)
        for package, expected in (("portable", targets.EligibleTarget(mac)),
                                  ("linux-part", targets.ExcludedTarget(mac, "linux_only")),
                                  ("", targets.ExcludedTarget(mac, "linux_only"))):
            with self.subTest(package=package):
                self.assertEqual(targets.target_eligibility(self.root, package, targets.AnyEligibleTarget())[0], expected)
        _ = (self.root / "Cargo.toml").write_text("[workspace]\nmembers=[\n")
        self.assertEqual(targets.target_eligibility(self.root, "", targets.AnyEligibleTarget())[0],
                         targets.ExcludedTarget(mac, "repo"))

    def test_unknown_repository_excludes_mac_without_excluding_linux(self) -> None:
        with mock.patch.object(eligibility, "repository_identity", return_value=eligibility.UNKNOWN_REPOSITORY):
            results = targets.target_eligibility(self.root, "hana", targets.AnyEligibleTarget())
        self.assertEqual(results[0], targets.ExcludedTarget(targets.SshTarget("mac", "macos", self.settings), "repo"))
        self.assertEqual(results[1], targets.EligibleTarget(targets.LocalTarget("natedev", "linux")))

    def test_constraints_report_a_closed_mac_lane_before_linux_only(self) -> None:
        _ = write_config_fixture(self.settings, "linux_only.hana=hana\n", template="mac_test")
        _ = write_config_fixture(self.root / "build_targets.conf", "lanes.mac.hana=0\n")
        self.assertEqual(self.constraint_rows(), [
            "any_target", f"mac\texcluded\trepo\t{self.settings}\tmacos", "natedev\teligible\t-\t-\t-",
        ])

    def test_constraints_name_the_missing_mac_lane_key(self) -> None:
        registry = self.root / "build_targets.conf"
        _ = registry.write_text(registry.read_text().replace("lanes.mac.hana=1\n", ""))
        reason = "The lane is missing. Set lanes.mac.hana in build_targets.conf."
        self.assertEqual(self.constraint_rows(), [
            "any_target", f"mac\texcluded\t{reason}\t{self.settings}\tmacos", "natedev\teligible\t-\t-\t-",
        ])

    def test_constraints_exclude_a_second_mac_with_its_switch_off(self) -> None:
        settings = self.root / "mac2.conf"
        _ = write_config_fixture(settings, "host=test-mac2\n", template="mac_test")
        _ = write_config_fixture(self.root / "build_targets.conf",
                                 "targets=mac,natedev,mac2\nkind.mac2=ssh\nplatform.mac2=macos\n"
                                 + "settings.mac2=mac2.conf\nenabled.mac2=off\nlanes.mac2.hana=1\n")
        self.assertEqual(self.constraint_rows(), [
            "any_target", f"mac\teligible\t-\t{self.settings}\tmacos", "natedev\teligible\t-\t-\t-",
            f"mac2\texcluded\toff\t{settings}\tmacos",
        ])

    def constraint_rows(self) -> list[str]:
        mirror = fixture_mac_mirror(self.root, "hana", "https://fixture.invalid/hana")
        args = build_targets.CliArguments()
        args.repo_root, args.kind, args.package = str(self.root), "test", "hana"
        with (mock.patch.object(claim_state, "mac_repository_identity", return_value=mirror),
              target_config.command_configuration(), redirect_stdout(io.StringIO()) as output):
            self.assertEqual(build_targets.command_constraints(args), 0)
        return output.getvalue().splitlines()

    def test_reversed_order_and_alternate_settings_decide_eligibility(self) -> None:
        alternate = self.root / "alternate.conf"
        _ = write_config_fixture(alternate, "linux_only.hana=hana\n", template="mac_test")
        config = self.write_config(
            "targets=natedev,mac\nkind.natedev=local\nplatform.natedev=linux\n"
            + "kind.mac=ssh\nplatform.mac=macos\nsettings.mac=alternate.conf\n"
            + "enabled.mac=on\nlanes.mac.hana=1\nenabled.natedev=on\nlanes.natedev.hana=unlimited\n"
        )
        with mock.patch.dict(os.environ, {"CONF_DIR": str(Path(config).parent)}):
            results = targets.target_eligibility(self.root, "hana", targets.AnyEligibleTarget())
        self.assertEqual(results, (targets.EligibleTarget(targets.LocalTarget("natedev", "linux")),
                                  targets.ExcludedTarget(targets.SshTarget("mac", "macos", alternate), "linux_only")))

    def test_routing_results_are_frozen_domain_values(self) -> None:
        for value in (targets.AnyEligibleTarget(), targets.LocalRequired("reason"),
                      targets.EligibleTarget(targets.LocalTarget("natedev", "linux")),
                      targets.ExcludedTarget(targets.SshTarget("mac", "macos", self.settings), "repo")):
            self.assertTrue(is_dataclass(value))
            with self.assertRaises(FrozenInstanceError):
                setattr(value, "reason", "changed")


class TargetStateTests(IsolatedTargetTest):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(mock.patch.object(targets, "utc_now", return_value=NOW))

    def mac(self) -> targets.SshTarget:
        return targets.SshTarget("mac", "macos", self.settings)

    def test_local_without_holders_is_free(self) -> None:
        self.assertEqual(targets.target_state(targets.LocalTarget("natedev", "linux")), targets.Free())

    def test_missing_holder_directory_is_free(self) -> None:
        self.holders.rmdir()
        self.assertEqual(targets.target_state(targets.LocalTarget("natedev", "linux")), targets.Free())

    def test_local_eta_is_expected_release(self) -> None:
        self.write_holder(END.isoformat())
        before = (self.holders / "hana").read_bytes()
        for now, end, text in (
            (NOW, targets.ReleaseEstimated(END), "release expected 22:05 UTC"),
            (END, targets.ReleaseOverdue(END), "release overdue since 22:05 UTC"),
            (END + timedelta(seconds=1), targets.ReleaseOverdue(END), "release overdue since 22:05 UTC"),
        ):
            with self.subTest(now=now), mock.patch.object(targets, "utc_now", return_value=now), \
                 mock.patch.dict(os.environ, {"USER_ZONE": "UTC"}), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(targets.target_state(targets.LocalTarget("natedev", "linux")),
                                 targets.Held("hana", "render checks", SINCE, end, targets.HolderSession("hana")))
                self.assertEqual(build_targets.command_status(), 0)
                self.assertIn(f"natedev: held by hana since 20:05 UTC {text} — render checks", output.getvalue())
                self.assertEqual((self.holders / "hana").read_bytes(), before)

    def test_local_without_eta_is_held_until_release(self) -> None:
        self.write_holder()
        self.assertEqual(targets.target_state(targets.LocalTarget("natedev", "linux")),
                         targets.Held("hana", "render checks", SINCE, targets.UntilReleased(), targets.HolderSession("hana")))

    def test_past_local_eta_does_not_release_hold(self) -> None:
        eta = NOW - timedelta(minutes=1)
        self.write_holder(eta.isoformat())
        self.assertEqual(targets.target_state(targets.LocalTarget("natedev", "linux")),
                         targets.Held("hana", "render checks", SINCE, targets.ReleaseOverdue(eta), targets.HolderSession("hana")))

    def test_mac_without_block_or_claim_is_free(self) -> None:
        self.assertEqual(targets.target_state(self.mac()), targets.Free())

    def test_mac_active_block_expires_at_recorded_time(self) -> None:
        self.write_block()
        self.assertEqual(targets.target_state(self.mac()),
                         targets.Held("hana", "render checks", SINCE, targets.ExpiresAt(END), targets.HolderSession("hana-session")))

    def claim_mac(self) -> tuple[int, str]:
        args = mac_test.CliArguments()
        args.pid = os.getpid()
        args.what = "nextest hana"
        args.worktree = str(self.root)
        output = io.StringIO()
        with mock.patch.object(process_identity, "process_start", return_value=process_identity.Started("test-run-start")), \
             mock.patch.object(mac_test, "start_claim_watcher") as watcher:
            with redirect_stdout(output):
                code = mac_test.command_claim(args, mac_test.StatePaths(self.mac_state))
        if code == 0:
            watcher.assert_called_once()
            paths = cast(mac_test.StatePaths, watcher.call_args.args[0])
            self.assertEqual(paths.directory, self.mac_state)
        else:
            watcher.assert_not_called()
        return code, output.getvalue()

    def test_retained_expired_block_is_held_and_refuses_claim(self) -> None:
        self.write_block(NOW - timedelta(seconds=1))
        block = self.mac_state / "block.json"
        before = block.read_bytes()
        state = targets.target_state(self.mac())
        self.assertEqual(state, targets.Held("hana", "render checks", SINCE, targets.AwaitingBlockRemoval(NOW - timedelta(seconds=1)),
                                             targets.HolderSession("hana-session")))
        self.assertEqual(block.read_bytes(), before)
        self.assertEqual(self.claim_mac(), (10, "blocked by hana: render checks\n"))

    def test_lifted_expired_block_is_free_and_allows_claim(self) -> None:
        self.write_block(NOW - timedelta(seconds=1))
        (self.mac_state / "block.json").unlink()
        self.assertEqual(targets.target_state(self.mac()), targets.Free())
        self.assertEqual(self.claim_mac(), (0, "claimed\n"))

    def test_pending_blocks_refuse_claims_before_and_after_expiry(self) -> None:
        cases: tuple[tuple[datetime, targets.HoldEnd], ...] = (
            (END, targets.ExpiresAt(END)),
            (NOW - timedelta(seconds=1), targets.AwaitingBlockRemoval(NOW - timedelta(seconds=1))),
        )
        for expires, end in cases:
            with self.subTest(expires=expires):
                block = mac_test.PendingMacBlock(
                    "hana", "render checks", SINCE, expires,
                    mac_test.HolderQueue("hana"), mac_test.NO_SHOWRUNNER,
                    "off_by_this_block", mac_test.WAITING_ON_CI_JOB,
                )
                path = self.mac_state / "block.json"
                mac_test.write_block(path, block)
                before = path.read_bytes()
                self.assertEqual(targets.target_state(self.mac()), targets.Held("hana", "render checks", SINCE, end))
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(self.claim_mac(), (10, "blocked by hana: render checks\n"))

    def test_mac_block_expires_at_current_time(self) -> None:
        self.write_block(NOW)
        state = targets.target_state(self.mac())
        self.assertEqual(state, targets.Held("hana", "render checks", SINCE, targets.AwaitingBlockRemoval(NOW), targets.HolderSession("hana-session")))
        self.assertEqual(self.claim_mac(), (10, "blocked by hana: render checks\n"))

    def write_backoff(self, text: str) -> None:
        from scripts.mac_test import eligibility

        path = eligibility.backoff_path("mac")
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(text, encoding="utf-8")

    def test_block_precedes_an_unreadable_backoff(self) -> None:
        self.write_block()
        self.write_backoff("not a time")
        snapshot = targets.ssh_target_snapshot(self.mac())
        self.assertEqual(snapshot.states, (targets.Held("hana", "render checks", SINCE, targets.ExpiresAt(END),
                                                        targets.HolderSession("hana-session")),))

    def test_backoff_without_block_names_its_state(self) -> None:
        cases = (("not a time", "retry backoff: could not convert string to float: 'not a time'"),
                 ("nan", "retry backoff: backoff time is not finite"))
        for text, reason in cases:
            with self.subTest(text=text):
                self.write_backoff(text)
                self.assertEqual(targets.ssh_target_snapshot(self.mac()).states, (targets.StateUnreadable(reason),))
        self.write_backoff(str((NOW + timedelta(minutes=1)).timestamp()))
        self.assertEqual(targets.ssh_target_snapshot(self.mac()).states, (targets.Unreachable("retry backoff"),))
        self.write_backoff(str((NOW - timedelta(minutes=1)).timestamp()))
        self.assertEqual(targets.ssh_target_snapshot(self.mac()).states, (targets.Free(),))

    def test_local_snapshot_lists_every_holder_and_an_unrecorded_start(self) -> None:
        self.write_holder(END.isoformat())
        _ = (self.holders / "sweep").write_text("cargo sweep without a time", encoding="utf-8")
        states = sorted(targets.local_hold_states(), key=lambda state: getattr(state, "holder", ""))
        self.assertEqual(states, [
            targets.Held("hana", "render checks", SINCE, targets.ReleaseEstimated(END), targets.HolderSession("hana")),
            targets.Held("sweep", "cargo sweep without a time", targets.StartNotRecorded(), targets.UntilReleased(),
                         targets.HolderSession("sweep")),
        ])

    def test_live_claim_is_running(self) -> None:
        self.write_claim()
        with mock.patch.object(process_identity, "process_start", return_value=process_identity.Started("test-run-start")):
            self.assertEqual(
                targets.target_state(self.mac()),
                targets.Running((targets.RunningJob("nextest hana", SINCE, targets.NOT_SEEN_IDLE),)),
            )

    def test_each_live_repository_claim_is_a_running_job_oldest_first(self) -> None:
        later = SINCE + timedelta(minutes=10)
        self.write_claim("claims/cargo-liner.json", "nextest cargo-liner", later)
        liner = self.mac_state / "claims" / "cargo-liner.json"
        record = cast(dict[str, object], json.loads(liner.read_text(encoding="utf-8")))
        record["idle_since"] = END.isoformat()
        _ = liner.write_text(json.dumps(record), encoding="utf-8")
        self.write_claim("claims/hana.json")
        with mock.patch.object(process_identity, "process_start", return_value=process_identity.Started("test-run-start")):
            self.assertEqual(targets.target_state(self.mac()), targets.Running((
                targets.RunningJob("nextest hana", SINCE, targets.NOT_SEEN_IDLE),
                targets.RunningJob("nextest cargo-liner", later, targets.IdleSince(END)),
            )))

    def test_identical_running_descriptions_keep_each_claims_holder_session(self) -> None:
        for name, session_id in (("first", "report-session"), ("second", "inspector-session")):
            self.write_claim(f"claims/{name}.json")
            path = self.mac_state / "claims" / f"{name}.json"
            record = cast(dict[str, object], json.loads(path.read_text()))
            record["holder_session"] = session_id
            _ = path.write_text(json.dumps(record))
        with mock.patch.object(process_identity, "process_start", return_value=process_identity.Started("test-run-start")):
            state = targets.target_state(self.mac())
        self.assertEqual(state, targets.Running((
            targets.RunningJob("nextest hana", SINCE, targets.NOT_SEEN_IDLE, targets.HolderSession("report-session")),
            targets.RunningJob("nextest hana", SINCE, targets.NOT_SEEN_IDLE, targets.HolderSession("inspector-session")),
        )))

    def test_ended_repository_claim_leaves_only_live_jobs(self) -> None:
        record: ClaimRecord = {
            "claim_id": "ended-claim", "episode": "fixture-episode", "attempt": "fixture-attempt",
            "submitting_session": "",
            "pid": 12345,
            "proc_start": "ended-run-start",
            "what": "nextest cargo-liner",
            "worktree": str(self.root / "cargo-liner"),
            "since": SINCE.isoformat(),
        }
        (self.mac_state / "claims").mkdir()
        _ = (self.mac_state / "claims" / "cargo-liner.json").write_text(json.dumps(record), encoding="utf-8")
        self.write_claim("claims/hana.json")
        with mock.patch.object(process_identity, "process_start", return_value=process_identity.Started("test-run-start")):
            self.assertEqual(
                targets.target_state(self.mac()),
                targets.Running((targets.RunningJob("nextest hana", SINCE, targets.NOT_SEEN_IDLE),)),
            )

    def test_invalid_repository_claim_is_a_state_read_failure(self) -> None:
        claim = self.mac_state / "claims" / "hana.json"
        claim.parent.mkdir()
        _ = claim.write_text("{}", encoding="utf-8")
        self.assertEqual(targets.target_state(self.mac()), targets.StateUnreadable(f"{claim} has an invalid run record"))

    def test_claim_with_gone_run_is_free(self) -> None:
        self.write_claim()
        with mock.patch.object(process_identity, "process_start", return_value=process_identity.Gone()):
            self.assertEqual(targets.target_state(self.mac()), targets.Free())

    def test_claim_with_reused_pid_is_free(self) -> None:
        self.write_claim()
        with mock.patch.object(process_identity, "process_start", return_value=process_identity.Started("different-run-start")):
            self.assertEqual(targets.target_state(self.mac()), targets.Free())

    def test_active_block_precedes_live_claim(self) -> None:
        self.write_block()
        self.write_claim()
        with mock.patch.object(process_identity, "process_start", return_value=process_identity.Started("test-run-start")):
            self.assertEqual(targets.target_state(self.mac()),
                             targets.Held("hana", "render checks", SINCE, targets.ExpiresAt(END), targets.HolderSession("hana-session")))

    def test_retained_expired_block_precedes_live_claim(self) -> None:
        self.write_block(NOW - timedelta(seconds=1))
        self.write_claim()
        with mock.patch.object(process_identity, "process_start", return_value=process_identity.Started("test-run-start")):
            self.assertIsInstance(targets.target_state(self.mac()), targets.Held)

    def test_state_reads_leave_records_unchanged(self) -> None:
        self.write_block(NOW - timedelta(seconds=1))
        self.write_claim()
        block = self.mac_state / "block.json"
        claim = self.mac_state / "run.json"
        before = (block.read_bytes(), claim.read_bytes())
        with mock.patch.object(process_identity, "process_start", return_value=process_identity.Gone()):
            self.assertIsInstance(targets.target_state(self.mac()), targets.Held)
        self.assertEqual((block.read_bytes(), claim.read_bytes()), before)

    def test_stale_claim_remains_after_free_state_read(self) -> None:
        self.write_claim()
        claim = self.mac_state / "run.json"
        before = claim.read_bytes()
        with mock.patch.object(process_identity, "process_start", return_value=process_identity.Gone()):
            self.assertEqual(targets.target_state(self.mac()), targets.Free())
        self.assertEqual(claim.read_bytes(), before)

    def test_unreadable_holder_is_a_state_read_failure(self) -> None:
        self.write_holder()
        holder = self.holders / "hana"
        original_stat = Path.stat

        def stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if path == holder:
                raise PermissionError("holder access denied")
            return original_stat(path, follow_symlinks=follow_symlinks)

        with mock.patch.object(Path, "stat", stat):
            self.assertEqual(
                targets.target_state(targets.LocalTarget("natedev", "linux")),
                targets.StateUnreadable("holder access denied"),
            )

    def test_holder_with_unreadable_content_is_held_as_the_build_hold_reads_it(self) -> None:
        holder = self.holders / "hana"
        _ = holder.write_bytes(b"\xff")
        state = targets.target_state(targets.LocalTarget("natedev", "linux"))
        self.assertIsInstance(state, targets.Held)
        if isinstance(state, targets.Held):
            self.assertEqual(
                (state.holder, state.reason, state.end),
                ("hana", "unreadable holder file", targets.UntilReleased()),
            )

    def test_invalid_json_block_is_a_state_read_failure(self) -> None:
        _ = (self.mac_state / "block.json").write_text("{", encoding="utf-8")
        self.assertIsInstance(targets.target_state(self.mac()), targets.StateUnreadable)

    def test_invalid_json_claim_is_a_state_read_failure(self) -> None:
        _ = (self.mac_state / "run.json").write_text("{", encoding="utf-8")
        self.assertIsInstance(targets.target_state(self.mac()), targets.StateUnreadable)

    def test_unreadable_block_is_a_state_read_failure(self) -> None:
        block = self.mac_state / "block.json"
        block.mkdir()
        state = targets.target_state(self.mac())
        self.assertIsInstance(state, targets.StateUnreadable)
        if isinstance(state, targets.StateUnreadable):
            self.assertIn(str(block), state.reason)

    def test_unreadable_claim_is_a_state_read_failure(self) -> None:
        claim = self.mac_state / "run.json"
        claim.mkdir()
        state = targets.target_state(self.mac())
        self.assertIsInstance(state, targets.StateUnreadable)
        if isinstance(state, targets.StateUnreadable):
            self.assertIn(str(claim), state.reason)

    def test_invalid_block_is_a_state_read_failure(self) -> None:
        block = self.mac_state / "block.json"
        _ = block.write_text("{}", encoding="utf-8")
        self.assertEqual(targets.target_state(self.mac()), targets.StateUnreadable(f"{block} has an invalid block record"))

    def test_invalid_claim_is_a_state_read_failure(self) -> None:
        claim = self.mac_state / "run.json"
        _ = claim.write_text("{}", encoding="utf-8")
        self.assertEqual(targets.target_state(self.mac()), targets.StateUnreadable(f"{claim} has an invalid run record"))

    def test_invalid_claim_precedes_blocked_state_like_claim_admission(self) -> None:
        self.write_block()
        claim = self.mac_state / "run.json"
        _ = claim.write_text("{}", encoding="utf-8")
        self.assertEqual(targets.target_state(self.mac()), targets.StateUnreadable(f"{claim} has an invalid run record"))
        self.assertEqual(self.claim_mac(), (12, f"state unreadable: {claim}\n"))

    def test_claim_with_invalid_timestamp_is_a_state_read_failure(self) -> None:
        record: ClaimRecord = {
            "claim_id": "invalid-time-claim", "episode": "fixture-episode", "attempt": "fixture-attempt",
            "submitting_session": "",
            "pid": 12345,
            "proc_start": "test-run-start",
            "what": "nextest hana",
            "worktree": str(self.root),
            "since": "invalid timestamp",
        }
        claim = self.mac_state / "run.json"
        _ = claim.write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(targets.target_state(self.mac()), targets.StateUnreadable(f"{claim} has an invalid since"))

    def test_unrelated_value_error_is_not_reported_as_state_failure(self) -> None:
        with mock.patch.object(mac_test, "read_claims", side_effect=ValueError("unrelated failure")):
            with self.assertRaisesRegex(ValueError, "unrelated failure"):
                _ = targets.target_state(self.mac())

    def test_target_state_does_not_probe_ssh(self) -> None:
        self.assertEqual(targets.target_state(self.mac()), targets.Free())
        self.write_block()
        self.assertEqual(targets.target_state(self.mac()),
                         targets.Held("hana", "render checks", SINCE, targets.ExpiresAt(END), targets.HolderSession("hana-session")))


class ReservationTests(IsolatedTargetTest):
    def test_takeover_retry_publishes_its_session_after_an_interrupted_publication(self) -> None:
        _ = self.write_config(
            "targets=mac\nkind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n"
            + "enabled.mac=on\nlanes.mac.hana=1\n" + UNREACHABLE_WAIT_FIXTURE)
        _ = write_config_fixture(self.settings, "host=test-mac\nlinux_only.hana=\n", template="mac_test")
        args = build_targets.CliArguments()
        args.target, args.kind, args.package = "mac", "test", "sample"
        args.repo_root, args.pid = str(self.root), os.getpid()
        reservation = self.root / "reservation.tsv"
        identity_file = self.root / "reservation.identity"
        args.reservation_file, args.claim_identity_file = str(reservation), str(identity_file)
        paths = mac_test.StatePaths(self.mac_state)
        session = OwningSession("cleanup-session")
        write_atomic = atomic_file.write_text_atomic

        def process_start(pid: int) -> process_identity.ProcessStart:
            return process_identity.Gone() if pid == 12345 else process_identity.Started("cleanup-start")

        for failed_path in (reservation, identity_file):
            with self.subTest(publication_failure=failed_path.name):
                reservation.unlink(missing_ok=True)
                identity_file.unlink(missing_ok=True)
                retained: mac_test.RemoteJobClaim = {
                    "claim_id": "kept-claim", "episode": "kept-episode", "attempt": "kept-attempt",
                    "submitting_session": "original-session", "holder_session": "original-holder",
                    "pid": 12345, "proc_start": "ended-start", "what": "older tests",
                    "worktree": str(self.root), "since": SINCE.isoformat(), "remote_host": "test-mac",
                }
                mac_test.write_json(paths.run, retained)

                def interrupted_write(path: Path, text: str) -> None:
                    if path == failed_path:
                        raise OSError("publication interrupted")
                    write_atomic(path, text)

                with mock.patch.dict(os.environ, {"CONF_DIR": str(self.root)}), \
                        mock.patch.object(session_owner, "owning_session", return_value=session), \
                        mock.patch.object(process_identity, "process_start", side_effect=process_start), \
                        mock.patch.object(mac_test, "target_claim_scope", return_value=mac_test.WHOLE_MAC), \
                        mock.patch.object(claim_state, "mac_repository_identity", return_value=claim_state.ResolvedMacMirror(
                            "fixture.invalid/hana", "hana", "hana.json", "hana", str(self.root))), \
                        mock.patch.object(repository, "repository_key", return_value="https://fixture.invalid/hana"), \
                        mock.patch.object(offload.ProcessController, "capture", return_value=offload.CommandOutput(0, "", "")):
                    with mock.patch.object(atomic_file, "write_text_atomic", side_effect=interrupted_write):
                        with self.assertRaisesRegex(OSError, "publication interrupted"):
                            _ = build_targets.command_reserve(args)
                    self.assertEqual(reservation.exists(), failed_path == identity_file)
                    self.assertFalse(identity_file.exists())
                    self.assertEqual(build_targets.command_reserve(args), 0)
                self.assertEqual(reservation.read_text(), f"mac\t{self.settings}\n")
                self.assertEqual(identity_file.read_text(),
                                 "kept-claim\tkept-episode\tkept-attempt\tcleanup-session\n")
                saved = mac_test.read_run(paths.run)
                self.assertNotIsInstance(saved, mac_test.NoRun)
                assert not isinstance(saved, mac_test.NoRun)
                self.assertEqual(saved["submitting_session"], "cleanup-session")
                owner_fields = ("pid", "proc_start", "submitting_session", "cleanup_pending",
                                "cleanup_previous_pid", "cleanup_previous_proc_start")
                self.assertEqual({key: value for key, value in saved.items() if key not in owner_fields},
                                 {key: value for key, value in retained.items() if key not in owner_fields})
                self.assertEqual((saved.get("cleanup_previous_pid"), saved.get("cleanup_previous_proc_start")),
                                 (retained["pid"], retained["proc_start"]))


class ValueTests(unittest.TestCase):
    def test_domain_values_are_frozen_dataclasses(self) -> None:
        values: tuple[object, ...] = (
            targets.LocalTarget("natedev", "linux"),
            targets.SshTarget("mac", "macos", Path("mac_test.conf")),
            targets.Free(),
            targets.RunningJob("nextest hana", SINCE, targets.IdleSince(END)),
            targets.Running((targets.RunningJob("nextest hana", SINCE, targets.NOT_SEEN_IDLE),)),
            targets.IdleSince(END),
            targets.NOT_SEEN_IDLE,
            targets.Held("hana", "render checks", SINCE, targets.UntilReleased()),
            targets.Unreachable("connection timed out"),
            targets.StateUnreadable("holder access denied"),
            targets.ExpiresAt(END),
            targets.ReleaseEstimated(END),
            targets.ReleaseOverdue(END),
            targets.UntilReleased(),
            targets.AwaitingBlockRemoval(),
        )
        for value in values:
            with self.subTest(value=type(value).__name__):
                with self.assertRaises(FrozenInstanceError):
                    setattr(value, "extra", "changed")

    def test_start_and_end_text_name_each_case(self) -> None:
        self.assertEqual(targets.start_text(SINCE, timezone.utc), "since 20:05 UTC")
        self.assertEqual(targets.start_text(targets.StartNotRecorded(), timezone.utc), "start not recorded")
        cases: tuple[tuple[targets.HoldEnd, str], ...] = (
            (targets.ExpiresAt(END), "until 22:05 UTC"),
            (targets.ReleaseEstimated(END), "expected release 22:05 UTC"),
            (targets.ReleaseOverdue(END), "release overdue since 22:05 UTC"),
            (targets.UntilReleased(), "until released"),
            (targets.AwaitingBlockRemoval(END), "awaiting unblock; requested expiry was 22:05 UTC"),
            (targets.AwaitingBlockRemoval(), "awaiting unblock"),
        )
        for end, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(targets.end_text(end, timezone.utc), expected)

    def test_step_route_follows_the_placement_client_order(self) -> None:
        # Each case: local, mac_only, target, writes_tree, then the route.
        cases: tuple[tuple[bool, bool, str, bool, target_config.StepRoute], ...] = (
            (True, True, "mac", True, target_config.WRITES_TREE),
            (True, True, "mac", False, target_config.LOCAL_CALLER),
            (False, True, "natedev", False, target_config.MAC_ONLY),
            (False, False, "natedev", False, target_config.PinnedTarget("natedev")),
            (False, False, "", False, target_config.ANY_ELIGIBLE_TARGET),
        )
        for local, mac_only, target, writes_tree, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(target_config.step_route(local=local, mac_only=mac_only, target=target,
                                                          writes_tree=writes_tree), expected)

if __name__ == "__main__":
    _ = unittest.main()
