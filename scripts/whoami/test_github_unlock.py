"""Test GitHub unlock observations with private files and fake commands."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Self, cast, override
from unittest.mock import call, patch

from scripts.agents import remote
from scripts.for_you.action import ActionStore
from scripts.lib import conf, file_lock, user_zone
from scripts.lint.memory_test_support import write_config_fixture
from scripts.whoami import github_unlock


AT = datetime(2026, 11, 28, 16, tzinfo=timezone.utc)
PEER_INTERVAL_MINUTES = 4
PEER_INTERVAL = timedelta(minutes=PEER_INTERVAL_MINUTES)
PEER_OBSERVATION = github_unlock.UnlockObservation(
    AT - timedelta(minutes=1), None, github_unlock.SshCache.WARM, AT)
GPG_COMMAND = ("gpg-connect-agent", "--no-autostart", "keyinfo --ssh-list", "/bye")
TOKEN_COMMAND = ("gpg", "--no-autostart", "--batch", "--yes", "--pinentry-mode", "error", "--quiet",
                 "--status-fd", "2", "--output", os.devnull, "--decrypt")
RELOAD_COMMAND = ("gpg-connect-agent", "--no-autostart", "RELOADAGENT", "/bye")
UNLOCK_DAYS = 2
LOCAL_END = AT + timedelta(days=UNLOCK_DAYS, seconds=-20)
PEER_END = AT + timedelta(days=UNLOCK_DAYS, minutes=-1)
SSH_COMMAND = ("ssh", "-o", "BatchMode=yes", "mac", github_unlock.REMOTE_OBSERVE)
MAC_UNKNOWN = github_unlock.MachineUnlock("mac", github_unlock.Unknown())


class FixtureClock(datetime):
    @classmethod
    @override
    def now(cls, tz: tzinfo | None = None) -> Self:
        return cls.fromtimestamp(AT.timestamp(), tz)


def cache(cached: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(GPG_COMMAND, 0, f"S KEYINFO unused unused unused unused {int(cached)}\nOK\n", "")


def peer_reply(observation: github_unlock.UnlockObservation = PEER_OBSERVATION) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(SSH_COMMAND, 0, observation.json_line(), "")


class GitHubUnlockTests(unittest.TestCase):
    config: Path = Path()
    notes: Path = Path()
    state: Path = Path()
    unlocked_at: Path = Path()

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.notes = root / "notes"
        self.notes.mkdir()
        self.state = root / ".local/state/github-unlock"
        self.unlocked_at = root / ".local/state/github-warmup/unlocked-at"
        self.unlocked_at.parent.mkdir(parents=True)
        self.write_unlock_time(AT - timedelta(seconds=20))
        config = self.config = root / "config" / "accounts.conf"
        _ = write_config_fixture(config, f"github_unlock_remote_read_minutes={PEER_INTERVAL_MINUTES}\n"
                                 + f"github_unlock_days={UNLOCK_DAYS}\n")
        _ = write_config_fixture(config.with_name("machines.conf"),
            "aliases=natedev mac\nnatedev.platform=linux\nnatedev.hosts=natedev\n"
            + "mac.platform=darwin\nmac.hosts=old-mac-host\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            "HOME": str(root),
            "AGENT_NOTES_DIR": str(self.notes), "CONF_DIR": str(config.parent),
        })))
        _ = self.enterContext(patch.object(remote, "local_machine", return_value="natedev"))
        _ = self.enterContext(patch.object(remote, "other_machine", return_value="mac"))
        _ = self.enterContext(patch.object(subprocess, "run", side_effect=AssertionError("Unexpected command.")))

    def write_unlock_time(self, at: datetime) -> None:
        _ = self.unlocked_at.write_text(f"{int(at.timestamp())}\n")

    def publish(self, *, at: datetime = AT, cached: bool = True,
                cache_reply: subprocess.CompletedProcess[str] | subprocess.TimeoutExpired | None = None,
                peer: subprocess.CompletedProcess[str] | subprocess.TimeoutExpired | None = None
                ) -> github_unlock.PublishResult | github_unlock.PeerReadFailed:
        replies = [cache(cached) if cache_reply is None else cache_reply]
        if peer is not None:
            replies.append(peer)
        with (patch.object(github_unlock, "datetime", FixtureClock),
              patch.object(FixtureClock, "now", return_value=FixtureClock.fromtimestamp(at.timestamp(), timezone.utc)),
              patch.object(subprocess, "run", side_effect=replies) as run):
            result = github_unlock.publish()
        switches = {"stdin": subprocess.DEVNULL, "capture_output": True, "env": {**os.environ, "LC_ALL": "C"},
                    "text": True, "check": False}
        expected = [call(GPG_COMMAND, timeout=2, **switches)]
        if peer is not None:
            expected.append(call(SSH_COMMAND, timeout=6, **switches))
        self.assertEqual(run.call_args_list, expected)
        return result

    def test_warm_state_uses_the_setting_for_each_machine(self) -> None:
        self.assertIs(self.publish(peer=peer_reply()),
                      github_unlock.PublishResult.COMPLETE)
        self.assertEqual(github_unlock.read_all(AT), (
            github_unlock.MachineUnlock("natedev", github_unlock.Warm(LOCAL_END), AT),
            github_unlock.MachineUnlock("mac", github_unlock.Warm(PEER_END), AT),
        ))
        document = cast(object, json.loads((self.state / "natedev.json").read_text()))
        self.assertEqual(document, {
            "unlocked_at": (AT - timedelta(seconds=20)).isoformat(),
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
        self.assertEqual(github_unlock.read_all(AT), (github_unlock.MachineUnlock("natedev", github_unlock.Locked(), AT), MAC_UNKNOWN))

    def test_no_gpg_agent_means_the_cache_is_cold(self) -> None:
        absent = subprocess.CompletedProcess(
            GPG_COMMAND, 0, "", "gpg-connect-agent: no gpg-agent running in this session\n")
        _ = self.publish(cache_reply=absent, peer=subprocess.CompletedProcess(SSH_COMMAND, 255, "", "offline"))
        self.assertEqual(github_unlock.read_all(AT), (github_unlock.MachineUnlock("natedev", github_unlock.Locked(), AT), MAC_UNKNOWN))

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
                    github_unlock.MachineUnlock("natedev", github_unlock.Unknown(), at), MAC_UNKNOWN))

    def test_unlock_locks_at_its_end_even_when_the_cache_is_warm(self) -> None:
        self.write_unlock_time(AT - timedelta(days=UNLOCK_DAYS))
        _ = self.publish(peer=subprocess.CompletedProcess(SSH_COMMAND, 255, "", "offline"))
        self.assertEqual(github_unlock.read_all(AT), (github_unlock.MachineUnlock("natedev", github_unlock.Locked(), AT), MAC_UNKNOWN))

    def test_missing_unlock_time_is_distinct_from_unreadable_time(self) -> None:
        self.unlocked_at.unlink()
        _ = self.publish(peer=subprocess.CompletedProcess(SSH_COMMAND, 255, "", "offline"))
        path = self.state / "natedev.json"
        self.assertIn('"unlocked_at": "missing"', path.read_text())
        self.assertEqual(github_unlock.read_all(AT), (github_unlock.MachineUnlock("natedev", github_unlock.Unknown(), AT), MAC_UNKNOWN))

        _ = self.unlocked_at.write_text("bad time")
        _ = self.publish()
        self.assertIn('"unlocked_at": "unreadable"', path.read_text())
        self.assertEqual(github_unlock.read_all(AT), (github_unlock.MachineUnlock("natedev", github_unlock.Unknown(), AT), MAC_UNKNOWN))

        self.unlocked_at.unlink()
        self.unlocked_at.mkdir()
        _ = self.publish(cached=False)
        self.assertIn('"unlocked_at": "unreadable"', path.read_text())
        self.assertEqual(github_unlock.read_all(AT), (github_unlock.MachineUnlock("natedev", github_unlock.Unknown(), AT), MAC_UNKNOWN))

    def test_local_observation_updates_each_run_and_peer_lock_arrives_over_ssh(self) -> None:
        _ = self.publish(peer=peer_reply())
        peer_path = self.state / "mac.json"
        saved = peer_path.read_bytes()
        before = AT + PEER_INTERVAL - timedelta(seconds=1)
        _ = self.publish(at=before)
        self.assertIn(f'"checked_at": "{before.isoformat()}"', (self.state / "natedev.json").read_text())
        self.assertEqual(peer_path.read_bytes(), saved)

        due = AT + PEER_INTERVAL
        locked = replace(PEER_OBSERVATION, ssh_key_cached=github_unlock.SshCache.COLD, checked_at=due)
        _ = self.publish(at=due, peer=peer_reply(locked))
        self.assertEqual(github_unlock.read_all(due)[1], github_unlock.MachineUnlock("mac", github_unlock.Locked(), due))
        self.assertEqual(list(self.notes.iterdir()), [])

    def test_daily_interval_requires_a_current_unlock(self) -> None:
        _ = write_config_fixture(self.config, "github_unlock_remote_read_minutes=1440\ngithub_unlock_days=7\n")
        _ = self.publish(peer=peer_reply())
        due = AT + timedelta(days=1)
        _ = self.publish(at=due - timedelta(seconds=1))
        _ = self.publish(at=due, peer=peer_reply(replace(PEER_OBSERVATION, checked_at=due)))
        for state, observation in (
            ("locked", replace(PEER_OBSERVATION, ssh_key_cached=github_unlock.SshCache.COLD)),
            ("unknown", replace(PEER_OBSERVATION, ssh_key_cached=github_unlock.SshCache.UNKNOWN)),
            ("late", replace(PEER_OBSERVATION, unlocked_at=AT - timedelta(days=4), checked_at=AT - timedelta(days=3))),
            ("ended", replace(PEER_OBSERVATION, unlocked_at=AT - timedelta(days=7) + timedelta(minutes=5))),
        ):
            with self.subTest(state=state):
                _ = (self.state / "mac.json").write_text(observation.json_line())
                _ = (self.state / "mac.attempt").write_text(AT.isoformat())
                _ = self.publish(at=AT + timedelta(seconds=299))
                _ = self.publish(at=AT + timedelta(minutes=5), peer=peer_reply())

    def test_filing_and_updating_a_github_step_request_a_check_on_the_next_pass(self) -> None:
        _ = write_config_fixture(self.config, "github_unlock_remote_read_minutes=1440\n")
        _ = self.publish(peer=peer_reply())
        store = ActionStore(self.state.parent / "actions")
        for minute, reason in enumerate(("Release", "Build"), start=1):
            _ = store.add(title="GitHub access", command="github-warmup", machine="mac", cwd="/fixture",
                          requested_by="fixture", reason=reason, waits="Build", concerns="GitHub",
                          dedupe_key="github-access")
            now = AT + timedelta(minutes=minute)
            _ = self.publish(at=now, peer=peer_reply(replace(PEER_OBSERVATION, checked_at=now)))
        self.assertEqual(len(store.list()), 1)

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
        self.assertEqual(github_unlock.read_all(stale)[1], replace(MAC_UNKNOWN, checked_at=AT, late=True))

    def test_reading_is_stale_after_three_configured_peer_intervals(self) -> None:
        _ = self.publish(peer=peer_reply())
        cutoff = AT + 3 * PEER_INTERVAL
        self.assertEqual(github_unlock.read_all(cutoff)[1],
                         github_unlock.MachineUnlock("mac", github_unlock.Warm(PEER_END), AT))
        self.assertEqual(github_unlock.read_all(cutoff, include_stale=True)[1],
                         github_unlock.MachineUnlock("mac", github_unlock.Warm(PEER_END), AT))
        stale = cutoff + timedelta(microseconds=1)
        self.assertEqual(github_unlock.read_all(stale)[1], replace(MAC_UNKNOWN, checked_at=AT, late=True))
        self.assertEqual(github_unlock.read_all(stale, include_stale=True)[1],
                         github_unlock.MachineUnlock("mac", github_unlock.Warm(PEER_END), AT, late=True))

        _ = write_config_fixture(self.config, "github_unlock_remote_read_minutes=1440\ngithub_unlock_days=7\n")
        before = AT - timedelta(seconds=1)
        for index, limit in enumerate((timedelta(minutes=15), timedelta(days=3))):
            cutoff = AT + limit
            current = github_unlock.read_all(cutoff)[index]
            self.assertFalse(current.late)
            self.assertTrue(github_unlock.has_warm_observation_after(current.machine, before, now=cutoff))
            stale = cutoff + timedelta(microseconds=1)
            self.assertTrue(github_unlock.read_all(stale)[index].late)
            self.assertFalse(github_unlock.has_warm_observation_after(current.machine, before, now=stale))

    def test_check_time_has_sixty_seconds_of_clock_tolerance(self) -> None:
        _ = self.publish(peer=peer_reply())
        limit = AT - timedelta(seconds=60)
        self.assertEqual(github_unlock.read_all(limit)[1],
                         github_unlock.MachineUnlock("mac", github_unlock.Warm(PEER_END), AT))
        ahead = limit - timedelta(microseconds=1)
        self.assertEqual(github_unlock.read_all(ahead)[1], replace(MAC_UNKNOWN, checked_at=AT))
        self.assertEqual(github_unlock.read_all(ahead, include_stale=True)[1], replace(MAC_UNKNOWN, checked_at=AT))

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
              patch.object(subprocess, "run", side_effect=[cache()])):
            self.assertIs(github_unlock.publish(), github_unlock.PublishResult.COMPLETE)
        with (patch.object(remote, "local_machine", return_value="old-mac-host"),
              patch.object(remote, "other_machine", return_value="natedev")):
            self.assertEqual(github_unlock.read_all(AT), (
                github_unlock.MachineUnlock("mac", github_unlock.Warm(LOCAL_END), AT),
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
            github_unlock.MachineUnlock("natedev", github_unlock.Warm(LOCAL_END), AT), MAC_UNKNOWN,
        ))

    def test_publish_skips_a_run_when_another_publisher_holds_the_lock(self) -> None:
        self.state.mkdir(parents=True)
        lock_path = self.state / "publish.lock"
        with file_lock.exclusive(lock_path):
            self.assertIs(github_unlock.publish(), github_unlock.PublishResult.BUSY)
        self.assertEqual(list(self.state.iterdir()), [lock_path])

    def test_the_mac_saves_its_state_one_time_each_day(self) -> None:
        _ = write_config_fixture(self.config, "github_unlock_remote_read_minutes=1440\ngithub_unlock_days=7\n")
        saved = self.state / "mac.json"
        natedev_reply = peer_reply()
        with (patch.object(remote, "local_machine", return_value="old-mac-host"),
              patch.object(remote, "other_machine", return_value="natedev"),
              patch.object(github_unlock, "datetime", FixtureClock)):
            for elapsed, reads, checked in ((timedelta(0), 1, timedelta(0)), (timedelta(seconds=30), 0, timedelta(0)),
                                            (timedelta(hours=23, minutes=59), 0, timedelta(0)),
                                            (timedelta(days=1), 1, timedelta(days=1)),
                                            (timedelta(hours=1), 1, timedelta(hours=1))):
                at = AT + elapsed
                with (self.subTest(elapsed=elapsed),
                      patch.object(FixtureClock, "now", return_value=FixtureClock.fromtimestamp(at.timestamp(), timezone.utc)),
                      patch.object(subprocess, "run", side_effect=[cache(), natedev_reply] * reads) as run):
                    self.assertIs(github_unlock.publish_when_due(), github_unlock.PublishResult.COMPLETE)
                    self.assertEqual(run.call_count, 2 * reads)
                    document = cast(dict[str, str], json.loads(saved.read_text()))
                    self.assertEqual(document["checked_at"], (AT + checked).isoformat())
            _ = saved.write_text("{not json")
            with patch.object(subprocess, "run", side_effect=[cache(), subprocess.CompletedProcess(SSH_COMMAND, 255, "", "")]):
                (self.state / "natedev.attempt").unlink()
                self.assertEqual(github_unlock.publish_when_due(), github_unlock.PeerReadFailed("natedev"))

    def test_the_mac_reads_natedev_again_after_a_failed_read(self) -> None:
        _ = write_config_fixture(self.config, "github_unlock_remote_read_minutes=1440\ngithub_unlock_days=7\n")
        failed = subprocess.CompletedProcess(SSH_COMMAND, 255, "", "")
        read = peer_reply()
        with (patch.object(remote, "local_machine", return_value="old-mac-host"),
              patch.object(remote, "other_machine", return_value="natedev"),
              patch.object(sys, "argv", ["github_unlock.py", "publish"]),
              patch.object(github_unlock, "datetime", FixtureClock)):
            for elapsed, reply in ((timedelta(0), read), (timedelta(days=1), failed),
                                   (timedelta(days=1, minutes=4), None), (timedelta(days=1, minutes=5), failed),
                                   (timedelta(days=1, minutes=9), None), (timedelta(days=1, minutes=10), read),
                                   (timedelta(days=1, minutes=15), None), (timedelta(days=2, minutes=9), None),
                                   (timedelta(days=2, minutes=10), read)):
                with (self.subTest(elapsed=elapsed),
                      patch.object(FixtureClock, "now", return_value=FixtureClock.fromtimestamp(
                          (AT + elapsed).timestamp(), timezone.utc)),
                      patch.object(subprocess, "run", side_effect=[] if reply is None else [cache(), reply]) as run,
                      redirect_stderr(io.StringIO()) as errors):
                    self.assertEqual(github_unlock.main(), int(reply is failed))
                    self.assertEqual(run.call_count, 0 if reply is None else 2)
                    self.assertEqual(errors.getvalue(), "GitHub unlock: could not read status from natedev\n"
                                     if reply is failed else "")

    def test_a_stopped_peer_read_repeats_after_five_minutes(self) -> None:
        _ = write_config_fixture(self.config, "github_unlock_remote_read_minutes=1440\ngithub_unlock_days=7\n")
        reply = peer_reply()
        with (patch.object(remote, "local_machine", return_value="old-mac-host"),
              patch.object(remote, "other_machine", return_value="natedev"),
              patch.object(github_unlock, "datetime", FixtureClock)):
            for elapsed, replies in ((timedelta(0), [cache(), KeyboardInterrupt()]), (timedelta(minutes=4), []),
                                     (timedelta(minutes=5), [cache(), reply]), (timedelta(minutes=10), [])):
                with (self.subTest(elapsed=elapsed),
                      patch.object(FixtureClock, "now", return_value=FixtureClock.fromtimestamp(
                          (AT + elapsed).timestamp(), timezone.utc)),
                      patch.object(subprocess, "run", side_effect=replies) as run):
                    if elapsed:
                        self.assertIs(github_unlock.publish_when_due(), github_unlock.PublishResult.COMPLETE)
                    else:
                        with self.assertRaises(KeyboardInterrupt):
                            _ = github_unlock.publish_when_due()
                    self.assertEqual(run.call_count, len(replies))

    def test_failed_probe_leaves_cache_unknown(self) -> None:
        with (patch.object(github_unlock, "datetime", FixtureClock),
              patch.object(subprocess, "run", side_effect=[
                  subprocess.TimeoutExpired(GPG_COMMAND, 2),
              ])):
            observation = github_unlock.observe()
        self.assertNotIn("lifetime_seconds", observation.json_line())
        self.assertIs(observation.ssh_key_cached, github_unlock.SshCache.UNKNOWN)

    def test_observe_cli_prints_one_line_and_writes_no_state(self) -> None:
        with (patch.object(sys, "argv", ["github_unlock.py", "observe"]),
              patch.object(github_unlock, "datetime", FixtureClock),
              patch.object(subprocess, "run", side_effect=[cache()]) as run,
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(github_unlock.main(), 0)
        self.assertEqual([entry.args[0] for entry in run.call_args_list], [GPG_COMMAND])
        self.assertEqual(output.getvalue().splitlines(), [
            github_unlock.UnlockObservation(AT - timedelta(seconds=20), None, github_unlock.SshCache.WARM, AT)
            .json_line().strip(),
        ])
        self.assertFalse(self.state.exists())

    def test_saved_peer_lifetime_does_not_change_the_end(self) -> None:
        old = PEER_OBSERVATION.json_line().replace("{", '{"lifetime_seconds": 600, ', 1)
        reply = subprocess.CompletedProcess(SSH_COMMAND, 0, old, "")
        _ = self.publish(peer=reply)
        self.assertEqual(github_unlock.read_all(AT), (
            github_unlock.MachineUnlock("natedev", github_unlock.Warm(LOCAL_END), AT),
            github_unlock.MachineUnlock("mac", github_unlock.Warm(PEER_END), AT),
        ))

    def test_new_setting_changes_the_end_without_a_new_observation(self) -> None:
        _ = self.publish(peer=peer_reply())
        _ = write_config_fixture(self.config, f"github_unlock_remote_read_minutes={PEER_INTERVAL_MINUTES}\n"
                                 + "github_unlock_days=1\n")
        self.assertEqual(github_unlock.read_all(AT)[0], github_unlock.MachineUnlock(
            "natedev", github_unlock.Warm(AT - timedelta(seconds=20) + timedelta(days=1)), AT))

    def test_end_reports_a_cold_cache(self) -> None:
        cold = replace(PEER_OBSERVATION, ssh_key_cached=github_unlock.SshCache.COLD)
        with (patch.object(github_unlock, "observe", return_value=cold),
              patch.object(sys, "argv", ["github_unlock.py", "end"]),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(github_unlock.main(), 1)
        self.assertEqual(output.getvalue(), "locked\n")

    def test_end_reports_the_setting_deadline(self) -> None:
        with (patch.object(github_unlock, "observe", return_value=PEER_OBSERVATION),
              patch.object(sys, "argv", ["github_unlock.py", "end"]),
              patch.object(user_zone, "user_zone", return_value=timezone.utc),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(github_unlock.main(), 0)
        self.assertEqual(output.getvalue(), "Mon 11-30 15:59 UTC\n")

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
