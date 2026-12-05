"""Test GitHub unlock observations with private files and fake commands."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Self, cast, override
from unittest.mock import call, patch

from scripts.agents import remote
from scripts.lib import conf, file_lock, user_zone
from scripts.lint.memory_test_support import write_config_fixture
from scripts.whoami import github_unlock


AT = datetime(2026, 11, 28, 16, tzinfo=timezone.utc)
PEER_INTERVAL_MINUTES = 4
PEER_INTERVAL = timedelta(minutes=PEER_INTERVAL_MINUTES)
PEER_OBSERVATION = github_unlock.UnlockObservation(
    AT - timedelta(minutes=1), 7200, github_unlock.SshCache.WARM, AT)
GPG_COMMAND = ("gpg-connect-agent", "--no-autostart", "keyinfo --ssh-list", "/bye")
AGENT_PID_COMMAND = ("gpg-connect-agent", "--no-autostart", "GETINFO pid", "/bye")
AGENT_PROCESS_COMMAND = ("ps", "-ww", "-p", "123", "-o", "lstart=", "-o", "args=")
TOKEN_COMMAND = ("gpg", "--no-autostart", "--batch", "--yes", "--pinentry-mode", "error", "--quiet",
                 "--status-fd", "2", "--output", os.devnull, "--decrypt")
RELOAD_COMMAND = ("gpg-connect-agent", "--no-autostart", "RELOADAGENT", "/bye")
UNLOCK_DAYS = 2
SSH_COMMAND = ("ssh", "-o", "BatchMode=yes", "mac", github_unlock.REMOTE_OBSERVE)
MAC_UNKNOWN = github_unlock.MachineUnlock("mac", github_unlock.Unknown())


class FixtureClock(datetime):
    @classmethod
    @override
    def now(cls, tz: tzinfo | None = None) -> Self:
        return cls.fromtimestamp(AT.timestamp(), tz)


def agent_pid(pid: int = 123) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(AGENT_PID_COMMAND, 0, f"D {pid}\nOK\n", "")


def agent_process_line(options: Path) -> str:
    return f"Sat Nov 28 14:50:55 2026 /bin/gpg-agent --options {options} --supervised"


def write_agent_options(path: Path, seconds: int) -> None:
    _ = path.write_text(
        f"default-cache-ttl {seconds}\nmax-cache-ttl {seconds}\n"
        + f"default-cache-ttl-ssh {seconds}\nmax-cache-ttl-ssh {seconds}\n"
    )


def agent_process(process: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(AGENT_PROCESS_COMMAND, 0, process + "\n", "")


def cache(cached: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(GPG_COMMAND, 0, f"S KEYINFO unused unused unused unused {int(cached)}\nOK\n", "")


def peer_reply(observation: github_unlock.UnlockObservation = PEER_OBSERVATION) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(SSH_COMMAND, 0, observation.json_line(), "")


class AgentLifetimeTests(unittest.TestCase):
    def test_agent_start_accepts_the_managed_linux_and_mac_commands(self) -> None:
        home = self.enterContext(tempfile.TemporaryDirectory())
        options = Path(home) / "gpg-agent.conf"
        write_agent_options(options, 600)
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"GNUPGHOME": home})))
        for pid, mode, launch_replies in (("123", "supervised", []), ("current", "daemon", [agent_pid()])):
            with self.subTest(mode=mode):
                process = agent_process_line(options).replace("--supervised", "--" + mode)
                with (patch.object(sys, "argv", ["github_unlock.py", "record-agent-limit", pid, "600", str(options)]),
                      patch.object(subprocess, "run", side_effect=[*launch_replies, agent_process(process)])):
                    self.assertEqual(github_unlock.main(), 0)
                self.assertEqual((Path(home) / "github-cache-limit").read_text(), f"123 600\n{process}\n")
                with patch.object(subprocess, "run", side_effect=[agent_pid(), agent_process(process), cache()]):
                    self.assertEqual(github_unlock.observe().lifetime_seconds, 600)

    def test_the_writer_rejects_an_agent_without_the_managed_options(self) -> None:
        home = self.enterContext(tempfile.TemporaryDirectory())
        options = Path(home) / "gpg-agent.conf"
        process = agent_process_line(options).replace(f" --options {options}", "")
        with (patch.dict(os.environ, {"GNUPGHOME": home}),
              patch.object(sys, "argv", ["github_unlock.py", "record-agent-limit", "current", "600", str(options)]),
              patch.object(subprocess, "run", side_effect=[agent_pid(), agent_process(process)])):
            self.assertEqual(github_unlock.main(), 1)
        self.assertFalse((Path(home) / "github-cache-limit").exists())


class GitHubUnlockTests(unittest.TestCase):
    config: Path = Path()
    notes: Path = Path()
    state: Path = Path()
    unlocked_at: Path = Path()
    limit_file: Path = Path()
    agent_options: Path = Path()
    agent_process: str = ""

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.notes = root / "notes"
        self.notes.mkdir()
        self.state = root / ".local/state/github-unlock"
        self.unlocked_at = root / ".local/state/github-warmup/unlocked-at"
        self.unlocked_at.parent.mkdir(parents=True)
        self.write_unlock_time(AT - timedelta(seconds=20))
        self.limit_file = root / ".gnupg" / "github-cache-limit"
        self.limit_file.parent.mkdir()
        self.agent_options = self.limit_file.with_name("gpg-agent.conf")
        self.agent_process = agent_process_line(self.agent_options)
        write_agent_options(self.agent_options, 600)
        _ = self.limit_file.write_text(f"123 600\n{self.agent_process}\n")
        config = self.config = root / "config" / "accounts.conf"
        _ = write_config_fixture(config, f"github_unlock_remote_read_minutes={PEER_INTERVAL_MINUTES}\n"
                                 + f"github_unlock_days={UNLOCK_DAYS}\n")
        _ = write_config_fixture(config.with_name("machines.conf"),
            "aliases=natedev mac\nnatedev.platform=linux\nnatedev.hosts=natedev\n"
            + "mac.platform=darwin\nmac.hosts=old-mac-host\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "HOME": str(root), "GNUPGHOME": str(self.limit_file.parent),
            "AGENT_NOTES_DIR": str(self.notes), "CONF_DIR": str(config.parent),
        })))
        _ = self.enterContext(patch.object(remote, "local_machine", return_value="natedev"))
        _ = self.enterContext(patch.object(remote, "other_machine", return_value="mac"))
        _ = self.enterContext(patch.object(subprocess, "run", side_effect=AssertionError("Unexpected command.")))

    def write_unlock_time(self, at: datetime) -> None:
        _ = self.unlocked_at.write_text(f"{int(at.timestamp())}\n")

    def publish(self, *, at: datetime = AT, cached: bool = True, ssh_ttl: int = 600, general_ttl: int = 800,
                cache_reply: subprocess.CompletedProcess[str] | subprocess.TimeoutExpired | None = None,
                peer: subprocess.CompletedProcess[str] | subprocess.TimeoutExpired | None = None
                ) -> github_unlock.PublishResult | github_unlock.PeerReadFailed:
        limit = min(ssh_ttl, general_ttl)
        write_agent_options(self.agent_options, limit)
        _ = self.limit_file.write_text(f"123 {limit}\n{self.agent_process}\n")
        replies = [agent_pid(), agent_process(self.agent_process), cache(cached) if cache_reply is None else cache_reply]
        if peer is not None:
            replies.append(peer)
        with (patch.object(github_unlock, "datetime", FixtureClock),
              patch.object(FixtureClock, "now", return_value=FixtureClock.fromtimestamp(at.timestamp(), timezone.utc)),
              patch.object(subprocess, "run", side_effect=replies) as run):
            result = github_unlock.publish()
        switches = {"stdin": subprocess.DEVNULL, "capture_output": True, "env": {**os.environ, "LC_ALL": "C"},
                    "text": True, "check": False}
        expected = [call(command, timeout=2, **switches)
                    for command in (AGENT_PID_COMMAND, AGENT_PROCESS_COMMAND, GPG_COMMAND)]
        if peer is not None:
            expected.append(call(SSH_COMMAND, timeout=6, **switches))
        self.assertEqual(run.call_args_list, expected)
        return result

    def test_warm_state_uses_the_smaller_lifetime_for_each_machine(self) -> None:
        self.assertIs(self.publish(ssh_ttl=800, general_ttl=600, peer=peer_reply()),
                      github_unlock.PublishResult.COMPLETE)
        self.assertEqual(github_unlock.read_all(AT), (
            github_unlock.MachineUnlock("natedev", github_unlock.Warm(AT + timedelta(seconds=580))),
            github_unlock.MachineUnlock("mac", github_unlock.Warm(AT + timedelta(seconds=7140))),
        ))
        document = cast(object, json.loads((self.state / "natedev.json").read_text()))
        self.assertEqual(document, {
            "unlocked_at": (AT - timedelta(seconds=20)).isoformat(), "lifetime_seconds": 600,
            "lifetime_verified": True,
            "ssh_key_cached": "warm", "checked_at": AT.isoformat(),
        })
        self.assertEqual(list(self.notes.iterdir()), [])

    def test_warm_observation_must_be_newer_than_the_supplied_time(self) -> None:
        _ = self.publish(cached=False, peer=peer_reply())
        before = AT - timedelta(microseconds=1)
        after = AT + timedelta(microseconds=1)
        stale = AT + 3 * PEER_INTERVAL + timedelta(microseconds=1)
        for machine, checked_after, now, expected in (
            ("MAC", before, AT, True),
            ("mac", AT, AT, False),
            ("mac", after, after, False),
            ("natedev", before, AT, False),
            ("mac", before, stale, False),
        ):
            with self.subTest(machine=machine, checked_after=checked_after, now=now):
                self.assertIs(github_unlock.has_warm_observation_after(machine, checked_after, now=now), expected)

    def test_cold_ssh_cache_locks_an_unlock_before_its_end(self) -> None:
        _ = self.publish(cached=False, peer=subprocess.CompletedProcess(SSH_COMMAND, 255, "", "offline"))
        self.assertEqual(github_unlock.read_all(AT), (github_unlock.MachineUnlock("natedev", github_unlock.Locked()), MAC_UNKNOWN))

    def test_no_gpg_agent_means_the_cache_is_cold(self) -> None:
        absent = subprocess.CompletedProcess(
            GPG_COMMAND, 0, "", "gpg-connect-agent: no gpg-agent running in this session\n")
        _ = self.publish(cache_reply=absent, peer=subprocess.CompletedProcess(SSH_COMMAND, 255, "", "offline"))
        self.assertEqual(github_unlock.read_all(AT), (github_unlock.MachineUnlock("natedev", github_unlock.Locked()), MAC_UNKNOWN))

    def test_other_gpg_agent_failures_leave_the_cache_unknown(self) -> None:
        failed_probes = (
            subprocess.CompletedProcess(GPG_COMMAND, 1, "", "gpg-connect-agent: permission denied"),
            subprocess.CompletedProcess(GPG_COMMAND, 0, "ERR 1 General error\n", ""),
            subprocess.CompletedProcess(GPG_COMMAND, 0, "", ""),
            subprocess.TimeoutExpired(GPG_COMMAND, 2),
        )
        for index, failure in enumerate(failed_probes):
            at = AT + timedelta(seconds=index)
            with self.subTest(failure=failure):
                _ = self.publish(at=at, cache_reply=failure,
                                 peer=subprocess.CompletedProcess(SSH_COMMAND, 255, "", "offline") if index == 0 else None)
                self.assertEqual(github_unlock.read_all(at), (
                    github_unlock.MachineUnlock("natedev", github_unlock.Unknown()), MAC_UNKNOWN))

    def test_unlock_locks_at_its_end_even_when_the_cache_is_warm(self) -> None:
        self.write_unlock_time(AT - timedelta(seconds=600))
        _ = self.publish(peer=subprocess.CompletedProcess(SSH_COMMAND, 255, "", "offline"))
        self.assertEqual(github_unlock.read_all(AT), (github_unlock.MachineUnlock("natedev", github_unlock.Locked()), MAC_UNKNOWN))

    def test_missing_unlock_time_is_distinct_from_unreadable_time(self) -> None:
        self.unlocked_at.unlink()
        _ = self.publish(peer=subprocess.CompletedProcess(SSH_COMMAND, 255, "", "offline"))
        path = self.state / "natedev.json"
        self.assertIn('"unlocked_at": "missing"', path.read_text())
        self.assertEqual(github_unlock.read_all(AT), (github_unlock.MachineUnlock("natedev", github_unlock.Locked()), MAC_UNKNOWN))

        _ = self.unlocked_at.write_text("bad time")
        _ = self.publish()
        self.assertIn('"unlocked_at": "unreadable"', path.read_text())
        self.assertEqual(github_unlock.read_all(AT), (github_unlock.MachineUnlock("natedev", github_unlock.Unknown()), MAC_UNKNOWN))

        self.unlocked_at.unlink()
        self.unlocked_at.mkdir()
        _ = self.publish(cached=False)
        self.assertIn('"unlocked_at": "unreadable"', path.read_text())
        self.assertEqual(github_unlock.read_all(AT), (github_unlock.MachineUnlock("natedev", github_unlock.Unknown()), MAC_UNKNOWN))

    def test_local_observation_updates_each_run_and_peer_lock_arrives_over_ssh(self) -> None:
        _ = self.publish(peer=peer_reply())
        peer_path = self.state / "mac.json"
        saved = peer_path.read_bytes()
        before = AT + PEER_INTERVAL - timedelta(seconds=1)
        _ = self.publish(at=before)
        self.assertIn(f'"checked_at": "{before.isoformat()}"', (self.state / "natedev.json").read_text())
        self.assertEqual(peer_path.read_bytes(), saved)

        due = AT + PEER_INTERVAL
        locked = github_unlock.UnlockObservation(PEER_OBSERVATION.unlocked_at, PEER_OBSERVATION.lifetime_seconds,
                                                 github_unlock.SshCache.COLD, due)
        _ = self.publish(at=due, peer=peer_reply(locked))
        self.assertEqual(github_unlock.read_all(due)[1], github_unlock.MachineUnlock("mac", github_unlock.Locked()))
        self.assertEqual(list(self.notes.iterdir()), [])

    def test_failed_peer_reads_keep_the_old_result_and_respect_the_interval(self) -> None:
        _ = self.publish(peer=peer_reply())
        peer_path = self.state / "mac.json"
        old = peer_path.read_bytes()
        for index, failure in enumerate((
            subprocess.TimeoutExpired(SSH_COMMAND, 6),
            subprocess.CompletedProcess(SSH_COMMAND, 255, peer_reply().stdout, "offline"),
            subprocess.CompletedProcess(SSH_COMMAND, 0, '{"checked_at": "bad response"}\n', ""),
        ), start=1):
            at = AT + index * PEER_INTERVAL
            with self.subTest(failure=failure):
                self.assertEqual(self.publish(at=at, peer=failure), github_unlock.PeerReadFailed("mac"))
                self.assertIs(self.publish(at=at + timedelta(seconds=30)), github_unlock.PublishResult.COMPLETE)
                self.assertEqual(peer_path.read_bytes(), old)
        stale = AT + 3 * PEER_INTERVAL + timedelta(seconds=30)
        self.assertEqual(github_unlock.read_all(stale)[1], MAC_UNKNOWN)

    def test_reading_is_stale_after_three_configured_peer_intervals(self) -> None:
        _ = self.publish(peer=peer_reply())
        cutoff = AT + 3 * PEER_INTERVAL
        self.assertEqual(github_unlock.read_all(cutoff)[1],
                         github_unlock.MachineUnlock("mac", github_unlock.Warm(AT + timedelta(seconds=7140))))
        self.assertEqual(github_unlock.read_all(cutoff + timedelta(microseconds=1))[1], MAC_UNKNOWN)

    def test_check_time_has_sixty_seconds_of_clock_tolerance(self) -> None:
        _ = self.publish(peer=peer_reply())
        limit = AT - timedelta(seconds=60)
        self.assertEqual(github_unlock.read_all(limit)[1],
                         github_unlock.MachineUnlock("mac", github_unlock.Warm(AT + timedelta(seconds=7140))))
        self.assertEqual(github_unlock.read_all(limit - timedelta(microseconds=1))[1], MAC_UNKNOWN)

    def test_unreadable_and_malformed_state_reports_unknown(self) -> None:
        self.state.mkdir(parents=True)
        (self.state / "mac.json").mkdir()
        _ = (self.state / "natedev.json").write_text("unreadable metadata\n")
        self.assertEqual(github_unlock.read_all(AT), (
            github_unlock.MachineUnlock("natedev", github_unlock.Unknown()),
            MAC_UNKNOWN,
        ))

    def test_a_renamed_mac_uses_the_configured_workstation_file(self) -> None:
        self.state.mkdir(parents=True)
        _ = (self.state / "old-mac-host.json").write_text(PEER_OBSERVATION.json_line())
        _ = (self.state / "natedev.attempt").write_text(AT.isoformat())
        with (patch.object(remote, "local_machine", return_value="new-mac-host"),
              patch.object(remote, "this_machine", return_value="mac"),
              patch.object(remote, "other_machine", return_value="natedev"),
              patch.object(github_unlock, "datetime", FixtureClock),
              patch.object(subprocess, "run", side_effect=[agent_pid(), agent_process(self.agent_process), cache()])):
            self.assertIs(github_unlock.publish(), github_unlock.PublishResult.COMPLETE)
        with (patch.object(remote, "local_machine", return_value="old-mac-host"),
              patch.object(remote, "other_machine", return_value="natedev")):
            self.assertEqual(github_unlock.read_all(AT), (
                github_unlock.MachineUnlock("mac", github_unlock.Warm(AT + timedelta(seconds=580))),
                github_unlock.MachineUnlock("natedev", github_unlock.Unknown()),
            ))
        self.assertTrue((self.state / "mac.json").is_file())
        self.assertFalse((self.state / "new-mac-host.json").exists())

    def test_missing_observations_show_unknown_for_both_machines(self) -> None:
        self.assertEqual(github_unlock.read_all(AT), (
            github_unlock.MachineUnlock("natedev", github_unlock.Unknown()), MAC_UNKNOWN,
        ))

    def test_old_peer_code_leaves_the_peer_unknown(self) -> None:
        old_peer = subprocess.CompletedProcess(SSH_COMMAND, 1, "", "No module named scripts.whoami.github_unlock")
        self.assertEqual(self.publish(peer=old_peer), github_unlock.PeerReadFailed("mac"))
        self.assertEqual(github_unlock.read_all(AT), (
            github_unlock.MachineUnlock("natedev", github_unlock.Warm(AT + timedelta(seconds=580))), MAC_UNKNOWN,
        ))

    def test_publish_skips_a_run_when_another_publisher_holds_the_lock(self) -> None:
        self.state.mkdir(parents=True)
        lock_path = self.state / "publish.lock"
        with file_lock.exclusive(lock_path):
            self.assertIs(github_unlock.publish(), github_unlock.PublishResult.BUSY)
        self.assertEqual(list(self.state.iterdir()), [lock_path])

    def test_failed_commands_observe_unknown_lifetime_and_cache_fields(self) -> None:
        with (patch.object(github_unlock, "datetime", FixtureClock),
              patch.object(subprocess, "run", side_effect=[
                  subprocess.TimeoutExpired(AGENT_PID_COMMAND, 2), subprocess.CompletedProcess(GPG_COMMAND, 1, "", ""),
              ])):
            observation = github_unlock.observe()
        self.assertIs(observation.lifetime_seconds, github_unlock.UnavailableLifetime.UNKNOWN)
        self.assertIs(observation.ssh_key_cached, github_unlock.SshCache.UNKNOWN)

    def test_observe_cli_prints_one_line_and_writes_no_state(self) -> None:
        with (patch.object(sys, "argv", ["github_unlock.py", "observe"]),
              patch.object(github_unlock, "datetime", FixtureClock),
              patch.object(subprocess, "run", side_effect=[agent_pid(), agent_process(self.agent_process), cache()]) as run,
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(github_unlock.main(), 0)
        self.assertEqual([entry.args[0] for entry in run.call_args_list],
                         [AGENT_PID_COMMAND, AGENT_PROCESS_COMMAND, GPG_COMMAND])
        self.assertEqual(output.getvalue().splitlines(), [
            github_unlock.UnlockObservation(AT - timedelta(seconds=20), 600, github_unlock.SshCache.WARM, AT)
            .json_line().strip(),
        ])
        self.assertFalse(self.state.exists())

    def test_unlock_days_end_an_unlock_before_a_longer_agent_lifetime(self) -> None:
        agent_ttl = int(timedelta(days=UNLOCK_DAYS + 1).total_seconds())
        _ = self.publish(ssh_ttl=agent_ttl, general_ttl=agent_ttl,
                         peer=subprocess.CompletedProcess(SSH_COMMAND, 255, "", "offline"))
        self.assertEqual(github_unlock.read_all(AT)[0], github_unlock.MachineUnlock(
            "natedev", github_unlock.Warm(AT - timedelta(seconds=20) + timedelta(days=UNLOCK_DAYS))))

    def test_new_setting_changes_the_end_without_a_new_observation(self) -> None:
        agent_ttl = 3 * 86400
        _ = self.publish(ssh_ttl=agent_ttl, general_ttl=agent_ttl, peer=peer_reply())
        _ = write_config_fixture(self.config, f"github_unlock_remote_read_minutes={PEER_INTERVAL_MINUTES}\n"
                                 + "github_unlock_days=1\n")
        self.assertEqual(github_unlock.read_all(AT)[0], github_unlock.MachineUnlock(
            "natedev", github_unlock.Warm(AT - timedelta(seconds=20) + timedelta(days=1))))

    def test_an_agent_with_a_different_pid_uses_the_setting_with_a_note(self) -> None:
        with patch.object(subprocess, "run", side_effect=[agent_pid(456), cache()]) as run:
            observation = github_unlock.observe()
        self.assertIs(observation.lifetime_seconds, github_unlock.UnavailableLifetime.UNKNOWN)
        self.assertEqual([entry.args[0] for entry in run.call_args_list], [AGENT_PID_COMMAND, GPG_COMMAND])
        with (patch.object(github_unlock, "observe", return_value=replace(observation, checked_at=AT)),
              patch.object(sys, "argv", ["github_unlock.py", "end"]),
              patch.object(user_zone, "user_zone", return_value=timezone.utc),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(github_unlock.main(), 0)
        self.assertEqual(output.getvalue(), "Mon 11-30 15:59 UTC (Agent cache limit unknown)\n")

    def test_a_reused_pid_does_not_verify_the_cache_limit(self) -> None:
        process = agent_process(self.agent_process.replace("14:50:55", "15:00:00"))
        with patch.object(subprocess, "run", side_effect=[agent_pid(), process, cache()]):
            self.assertIs(github_unlock.observe().lifetime_seconds, github_unlock.UnavailableLifetime.UNKNOWN)

    def test_missing_or_changed_options_do_not_verify_the_running_cache_limit(self) -> None:
        self.agent_options.unlink()
        for seconds in (None, 800):
            with self.subTest(seconds=seconds):
                if seconds is not None:
                    write_agent_options(self.agent_options, seconds)
                with patch.object(subprocess, "run", side_effect=[agent_pid(), agent_process(self.agent_process), cache()]):
                    self.assertIs(github_unlock.observe().lifetime_seconds, github_unlock.UnavailableLifetime.UNKNOWN)

    def test_old_observation_cannot_verify_the_running_cache_limit(self) -> None:
        self.state.mkdir()
        old = PEER_OBSERVATION.json_line().replace('"lifetime_verified": true, ', '')
        _ = (self.state / "mac.json").write_text(old)
        self.assertEqual(github_unlock.read_all(AT)[1], github_unlock.MachineUnlock(
            "mac", github_unlock.Warm(AT - timedelta(minutes=1) + timedelta(days=UNLOCK_DAYS), False)))

    def test_end_reports_a_cold_cache(self) -> None:
        cold = replace(PEER_OBSERVATION, ssh_key_cached=github_unlock.SshCache.COLD)
        with (patch.object(github_unlock, "observe", return_value=cold),
              patch.object(sys, "argv", ["github_unlock.py", "end"]),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(github_unlock.main(), 1)
        self.assertEqual(output.getvalue(), "locked\n")

    def test_end_reports_the_verified_cache_limit(self) -> None:
        with (patch.object(github_unlock, "observe", return_value=PEER_OBSERVATION),
              patch.object(sys, "argv", ["github_unlock.py", "end"]),
              patch.object(user_zone, "user_zone", return_value=timezone.utc),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(github_unlock.main(), 0)
        self.assertEqual(output.getvalue(), "Sat 11-28 17:59 UTC\n")

    def test_end_reports_an_unreadable_setting_as_unavailable_with_a_warm_cache(self) -> None:
        with (patch.object(conf, "read", side_effect=conf.Unusable("Fixture config is unusable.")),
              patch.object(github_unlock, "observe", return_value=PEER_OBSERVATION),
              patch.object(sys, "argv", ["github_unlock.py", "end"]),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(github_unlock.main(), 2)
        self.assertEqual(output.getvalue(), "unavailable\n")

    def test_end_reports_a_missing_warmup_time_as_unavailable_with_a_warm_cache(self) -> None:
        observation = replace(PEER_OBSERVATION, unlocked_at=github_unlock.UnavailableUnlockTime.MISSING)
        with (patch.object(github_unlock, "observe", return_value=observation),
              patch.object(sys, "argv", ["github_unlock.py", "end"]),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(github_unlock.main(), 2)
        self.assertEqual(output.getvalue(), "unavailable\n")

    def test_end_reports_an_invalid_time_zone_as_unavailable_with_a_warm_cache(self) -> None:
        with (patch.dict(os.environ, {"USER_ZONE": "Invalid/Fixture"}),
              patch.object(github_unlock, "observe", return_value=PEER_OBSERVATION),
              patch.object(sys, "argv", ["github_unlock.py", "end"]),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(github_unlock.main(), 2)
        self.assertEqual(output.getvalue(), "unavailable\n")

    def relock(self, *, unlocked_at: datetime, replies: list[subprocess.CompletedProcess[str]]
               ) -> tuple[github_unlock.Relock, list[tuple[str, ...]]]:
        self.write_unlock_time(unlocked_at)
        with (patch.object(github_unlock, "datetime", FixtureClock),
              patch.object(subprocess, "run", side_effect=replies) as run):
            result = github_unlock.relock()
        return result, [cast(tuple[str, ...], entry.args[0]) for entry in run.call_args_list]

    def test_relock_runs_no_command_before_the_unlock_days_end(self) -> None:
        self.assertEqual(self.relock(unlocked_at=AT - timedelta(days=UNLOCK_DAYS) + timedelta(seconds=1), replies=[]),
                         (github_unlock.Relock.NOT_DUE, []))

    def test_relock_clears_a_warm_cache_after_the_unlock_days_end(self) -> None:
        reload = subprocess.CompletedProcess(RELOAD_COMMAND, 0, "OK\n", "")
        self.assertEqual(self.relock(unlocked_at=AT - timedelta(days=UNLOCK_DAYS), replies=[cache(), reload]),
                         (github_unlock.Relock.RELOCKED, [GPG_COMMAND, RELOAD_COMMAND]))

    def test_relock_uses_the_saved_duration_on_its_next_check(self) -> None:
        unlocked_at = AT - timedelta(days=1)
        self.assertEqual(self.relock(unlocked_at=unlocked_at, replies=[]),
                         (github_unlock.Relock.NOT_DUE, []))
        _ = write_config_fixture(self.config, "github_unlock_days=1\n")
        reload = subprocess.CompletedProcess(RELOAD_COMMAND, 0, "OK\n", "")
        self.assertEqual(self.relock(unlocked_at=unlocked_at, replies=[cache(), reload]),
                         (github_unlock.Relock.RELOCKED, [GPG_COMMAND, RELOAD_COMMAND]))

    def test_relock_leaves_a_cold_cache_alone(self) -> None:
        command = (*TOKEN_COMMAND, str(Path.home() / ".config/gh/token.gpg"))
        token = subprocess.CompletedProcess(command, 2, "", "[GNUPG:] ERROR pkdecrypt_failed 67108949\n")
        self.assertEqual(self.relock(unlocked_at=AT - timedelta(days=UNLOCK_DAYS + 1),
                                     replies=[cache(cached=False), token]),
                         (github_unlock.Relock.COLD, [GPG_COMMAND, command]))

    def test_relock_checks_the_token_when_the_ssh_cache_is_cold(self) -> None:
        command = (*TOKEN_COMMAND, str(Path.home() / ".config/gh/token.gpg"))
        token = subprocess.CompletedProcess(command, 0, "", "")
        reload = subprocess.CompletedProcess(RELOAD_COMMAND, 0, "OK\n", "")
        self.assertEqual(self.relock(unlocked_at=AT - timedelta(days=UNLOCK_DAYS),
                                     replies=[cache(cached=False), token, reload]),
                         (github_unlock.Relock.RELOCKED, [GPG_COMMAND, command, RELOAD_COMMAND]))

    def test_relock_clears_the_cache_when_the_token_file_cannot_be_read(self) -> None:
        command = (*TOKEN_COMMAND, str(Path.home() / ".config/gh/token.gpg"))
        token = subprocess.CompletedProcess(command, 2, "", "gpg: can't open token.gpg: Permission denied\n")
        reload = subprocess.CompletedProcess(RELOAD_COMMAND, 0, "OK\n", "")
        self.assertEqual(self.relock(unlocked_at=AT - timedelta(days=UNLOCK_DAYS),
                                     replies=[cache(cached=False), token, reload]),
                         (github_unlock.Relock.RELOCKED, [GPG_COMMAND, command, RELOAD_COMMAND]))

    def test_relock_reports_a_failed_reload(self) -> None:
        refused = subprocess.CompletedProcess(RELOAD_COMMAND, 0, "ERR 67108881 Not implemented\n", "")
        self.assertEqual(self.relock(unlocked_at=AT - timedelta(days=UNLOCK_DAYS), replies=[cache(), refused]),
                         (github_unlock.Relock.FAILED, [GPG_COMMAND, RELOAD_COMMAND]))

    def test_relock_without_a_usable_setting_runs_no_command(self) -> None:
        with patch.object(conf, "read", side_effect=conf.Unusable("Fixture config is unusable.")):
            self.assertEqual(self.relock(unlocked_at=AT - timedelta(days=UNLOCK_DAYS), replies=[]),
                             (github_unlock.Relock.NO_SETTING, []))

    def test_relock_cli_prints_its_result_and_fails_only_on_a_failure(self) -> None:
        self.write_unlock_time(AT)
        with (patch.object(sys, "argv", ["github_unlock.py", "relock"]),
              patch.object(github_unlock, "datetime", FixtureClock),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(github_unlock.main(), 0)
        self.assertEqual(output.getvalue(), "not due\n")
