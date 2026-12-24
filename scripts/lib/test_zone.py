#!/usr/bin/env python3
"""zone.py: resolve a place to a zone, write it live on both machines, tell every session, and wait for main."""
from __future__ import annotations
from scripts.lint.memory_test_support import write_config_fixture

import io
import json
import os
import platform
import shlex
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import cast, override
from unittest import mock

from scripts.lib import conf_reads, live_settings, main_publish, zone
from scripts.lib.git_test_support import commit_repository
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

SCRIPT = Path(__file__).with_name("zone.py")
INITIAL_ZONE = "America/Chicago"
CONF_TEXT = f"# Test zone\nzone={INITIAL_ZONE}\n"
# Each fake logs its arguments as one JSON line; the fake ssh is offline while its OFFLINE file exists.
FAKE_SSH = """import json, pathlib, sys
here = pathlib.Path(__file__).parent
with open(here / "ssh.log", "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if (here / "OFFLINE").exists():
    print("ssh: connect to host mac port 22: No route to host", file=sys.stderr)
    sys.exit(255)
if "broadcast.py" in sys.argv[-1]:
    print("mac: m1 - unit director - sent")
    if (here / "SKIP_BROADCAST").exists():
        print("mac: Build: Mac [session:build] - skipped: inside the repeat window")
    if not (here / "NO_EXIT_CODE").exists():
        print("\\nrc=" + str(int((here / "FAIL_BROADCAST").exists())))
else:
    print("rc=0")
"""
FAKE_BROADCAST = """import json, pathlib, sys
with open(pathlib.Path(__file__).parent / "broadcast.log", "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
print("s1 - showrunner - sent")
print("s2 - unit director - sent")
"""


class ResolveTests(unittest.TestCase):
    NOW: datetime = datetime(2026, 10, 21, 22, tzinfo=timezone.utc)

    def test_an_iana_name_a_city_and_a_one_zone_label_resolve(self) -> None:
        for name, expected in (("America/Curacao", "America/Curacao"), ("america/curacao", "America/Curacao"),
                               ("Curacao", "America/Curacao"), ("Curaçao", "America/Curacao"),
                               ("new york", "America/New_York"), ("UTC", "UTC")):
            with self.subTest(name=name):
                self.assertEqual(zone.resolve(name, self.NOW), expected)

    def test_a_label_many_zones_use_is_refused_by_offset(self) -> None:
        with self.assertRaises(zone.Refusal) as refused:
            _ = zone.resolve("AST", self.NOW)
        message = str(refused.exception)
        self.assertIn("'AST' is the label of", message)
        self.assertIn("at UTC-04:00 (such as America/", message)
        self.assertIn("name the place or the IANA zone", message)

    def test_a_place_that_is_not_a_zone_is_refused(self) -> None:
        with self.assertRaises(zone.Refusal) as refused:
            _ = zone.resolve("Seattle", self.NOW)
        self.assertIn("no zone is named 'Seattle'; give the IANA zone of the place", str(refused.exception))


    def test_notice_tells_agents_to_let_the_tools_add_the_present_time(self) -> None:
        text = zone.notice("America/Curacao", INITIAL_ZONE)
        self.assertIn("Write no present time. Write only future times, such as an ETA. The tools add the present time.",
                      text)
        self.assertNotIn("Read the clock", text)


class StoredZoneTests(unittest.TestCase):
    def test_stored_uses_the_explicit_file_and_recovers_its_committed_zone(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conf = root / "user_zone.conf"
        _ = subprocess.run(["git", "-C", str(root), "init", "-q"], check=True, capture_output=True,
                           timeout=TEST_HANG_GUARD_SECS)
        _ = write_config_fixture(conf, f"zone={INITIAL_ZONE}\n")
        _ = commit_repository(root, "Set test zone", conf.name)
        conf.unlink()
        for contents, expected in ((None, INITIAL_ZONE), ("# no setting\n", INITIAL_ZONE),
                                   ("zone=\n", INITIAL_ZONE), ("zone= Europe/Paris \n", "Europe/Paris")):
            with self.subTest(contents=contents):
                if contents is not None:
                    _ = conf.write_text(contents, encoding="utf-8")
                reads = root / "reads"
                _ = reads.write_text("")
                with mock.patch.dict(os.environ, {"USER_ZONE": "UTC"}), conf_reads.record_reads(reads):
                    self.assertEqual(zone.stored(conf), expected)
                self.assertIn("user_zone", reads.read_text().splitlines())


@unittest.skipIf(platform.system() == "Darwin", "/zone set runs on natedev")
class SetTests(unittest.TestCase):
    root: Path = Path()
    checkout: Path = Path()
    fakes: Path = Path()
    env: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        _ = self.enterContext(redirect_stdout(io.StringIO()))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.checkout, origin, self.fakes = self.root / "checkout", self.root / "origin.git", self.root / "fakes"
        self.fakes.mkdir()
        _ = (self.fakes / "ssh.py").write_text(FAKE_SSH, encoding="utf-8")
        ssh = self.fakes / "ssh"
        _ = ssh.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{self.fakes / "ssh.py"}" "$@"\n', encoding="utf-8")
        ssh.chmod(0o755)
        _ = (self.fakes / "broadcast.py").write_text(FAKE_BROADCAST, encoding="utf-8")
        self.env = {key: value for key, value in os.environ.items() if key not in ("USER_ZONE", "XDG_STATE_HOME")}
        self.env.update({
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "ZONE_SSH": str(ssh), "ZONE_BROADCAST": str(self.fakes / "broadcast.py"),
            "ZONE_STATE": str(self.root / "state"), "CONF_DIR": str(self.checkout / "config"),
            "XDG_STATE_HOME": str(self.root / "xdg"),
        })
        _ = self.git(self.root, "init", "-q", "--bare", str(origin))
        _ = self.git(self.root, "init", "-q", "-b", "main", str(self.checkout))
        for arguments in (("config", "user.name", "tester"), ("config", "user.email", "tester@example.invalid"),
                          ("remote", "add", "origin", str(origin))):
            _ = self.git(self.checkout, *arguments)
        (self.checkout / "config").mkdir()
        _ = (self.checkout / "config/user_zone.conf").write_text(CONF_TEXT, encoding="utf-8")
        _ = write_config_fixture(self.checkout / "config/live_settings.conf",
            "fetch_seconds=10\nmac_pull_seconds=20\nmac_write_seconds=10\npush_seconds=10\n")
        _ = (self.checkout / "other.txt").write_text("work in progress\n", encoding="utf-8")
        _ = self.git(self.checkout, "add", "config/user_zone.conf", "config/live_settings.conf")
        _ = self.git(self.checkout, "commit", "-q", "-m", "start")
        _ = self.git(self.checkout, "push", "-q", "origin", "main")

    def git(self, cwd: Path, *arguments: str) -> str:
        return subprocess.run(["git", *arguments], cwd=cwd, env=self.env, capture_output=True, text=True,
                              check=True, timeout=TEST_HANG_GUARD_SECS).stdout

    def run_zone(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        """Run the zone command in this process with the command line's environment.

        Each child of the command captures its own output or sends it nowhere, so the two streams hold all of it.
        """
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), \
                redirect_stdout(output), redirect_stderr(errors):
            status = zone.main(list(arguments))
        return subprocess.CompletedProcess([str(SCRIPT), *arguments], status, output.getvalue(), errors.getvalue())

    def run_zone_line(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(SCRIPT), *arguments], env=self.env, capture_output=True,
                              text=True, check=False, timeout=TEST_HANG_GUARD_SECS)

    def log(self, name: str) -> list[list[str]]:
        path = self.fakes / name
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        return [[str(part) for part in json.loads(line)] for line in lines]  # pyright: ignore[reportAny]

    def queued(self) -> Path:
        return self.root / "state/mac.json"

    def test_set_writes_the_zone_live_on_both_machines_tells_them_and_waits_for_main(self) -> None:
        remote = self.git(self.checkout, "rev-parse", "origin/main")
        result = self.run_zone("set", "Curacao")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("zone: America/Curacao (AST, UTC-04:00); now ", result.stdout)
        self.assertIn(f"was: {INITIAL_ZONE}", result.stdout)
        self.assertIn("live now: zone=America/Curacao", result.stdout)
        self.assertIn("mac: live now: zone=America/Curacao", result.stdout)
        self.assertIn("main: waiting; the next merge or the notes timer adds this row", result.stdout)
        self.assertNotIn("mac: pulled", result.stdout)
        self.assertIn("broadcast: 2 sent", result.stdout)
        conf = (self.checkout / "config/user_zone.conf").read_text(encoding="utf-8")
        self.assertEqual(conf, CONF_TEXT.replace(INITIAL_ZONE, "America/Curacao"))
        self.assertEqual(self.git(self.checkout, "rev-parse", "origin/main"), remote)
        (write,) = self.log("ssh.log")
        self.assertIn("live_settings.py\" user_zone zone America/Curacao", write[-1])
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertEqual(live_settings.publish(self.checkout, wait=True), ["main: pushed", "mac: pulled"])
        self.assertEqual(self.git(self.checkout, "log", "-1", "--format=%s", "origin/main").strip(),
                         "zone(America/Curacao): set with /zone (AST)")
        self.assertEqual(self.git(self.checkout, "status", "--short").strip(), "?? other.txt")
        pull = self.log("ssh.log")[-1]
        self.assertIn(f"git fetch -q --no-write-fetch-head natedev:{self.checkout} main", pull[-1])
        (sent,) = self.log("broadcast.log")
        self.assertEqual(sent[:4], ["--from", "zone", "--all", sent[3]])
        self.assertRegex(
            sent[3],
            r"^The user's time zone is now America/Curacao \(AST, UTC-04:00\) as of [0-9]{2}:[0-9]{2} AST; "
            + rf"it was {INITIAL_ZONE}\. ",
        )
        self.assertFalse(self.queued().exists())

    def test_a_superseded_mac_write_sends_no_zone_notice(self) -> None:
        mac = self.root / "mac"
        _ = self.git(self.root, "clone", "--quiet", str(self.checkout), str(mac))
        mac_env = {**self.env, "HOME": str(mac), "CONF_DIR": str(mac / "config"),
                   "XDG_STATE_HOME": str(mac / "state")}
        receiver = str(SCRIPT.with_name("live_settings.py"))
        saved = subprocess.run([sys.executable, receiver, "user_zone", "zone", "Europe/Paris"],
                               env={**mac_env, "LIVE_SETTINGS_SAVE_ORDER": "2"}, capture_output=True,
                               text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(saved.returncode, 0, saved.stderr)
        ssh = main_publish.ssh

        def send(command: str, *, ssh_program: str, time_limit: main_publish.CommandTimeLimit,
                 host: str = "mac") -> subprocess.CompletedProcess[str] | str:
            if "live_settings.py" not in command:
                return ssh(command, ssh_program=ssh_program, time_limit=time_limit, host=host)
            order, _, _, *arguments = shlex.split(command.splitlines()[1])
            self.assertEqual(order, "LIVE_SETTINGS_SAVE_ORDER=1")
            done = subprocess.run([sys.executable, receiver, *arguments],
                                  env={**mac_env, "LIVE_SETTINGS_SAVE_ORDER": order.split("=", 1)[1]},
                                  capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
            done.stdout += f"\nrc={done.returncode}\n"
            return done

        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(main_publish, "ssh", side_effect=send), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(zone.set_zone("Curacao"), 0)
        self.assertIn("mac: a newer Save is already live", output.getvalue())
        self.assertNotIn("mac: live now:", output.getvalue())
        self.assertEqual(self.log("broadcast.log"), [])
        self.assertFalse(self.queued().exists())
        self.assertEqual((mac / "config/user_zone.conf").read_text(), CONF_TEXT.replace(INITIAL_ZONE, "Europe/Paris"))

    def test_an_offline_mac_is_queued_and_a_bare_zone_sends_it_later(self) -> None:
        _ = (self.fakes / "OFFLINE").write_text("", encoding="utf-8")
        result = self.run_zone("set", "America/Curacao")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("mac: not live yet (ssh: connect to host mac port 22: No route to host)", result.stdout)
        (sent,) = self.log("broadcast.log")
        self.assertEqual(sent[:3], ["--here", "--from", "zone"])
        self.assertTrue(self.queued().exists())
        still = self.run_zone()
        self.assertIn("mac: the America/Curacao change still waits since", still.stdout)
        (self.fakes / "OFFLINE").unlink()
        shown = self.run_zone()
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn("zone: America/Curacao (AST", shown.stdout)
        self.assertIn("mac: took the America/Curacao change queued at", shown.stdout)
        calls = self.log("ssh.log")
        self.assertIn("git fetch -q --no-write-fetch-head", calls[-2][-1])
        self.assertIn('broadcast.py" --here --from zone --all', calls[-1][-1])
        self.assertFalse(self.queued().exists())

        with self.subTest(queue="legacy pull without checkout fields"):
            _ = self.queued().write_text(json.dumps({"zone": "legacy", "text": "", "since": "2026-11-01",
                                                   "reason": "offline"}))
            shown = self.run_zone()
            self.assertEqual(shown.returncode, 0, shown.stderr)
            self.assertIn("mac: took the legacy change", shown.stdout)
            command = self.log("ssh.log")[-1][-1]
            self.assertIn('cd "$HOME"/.claude && { [ ! -f scripts/lib/waiting_rows.py ] || '
                          + "scripts/lib/py scripts/lib/waiting_rows.py fast-forward HEAD; } && tip=$(git ls-remote", command)
            self.assertIn(f"natedev:{self.checkout} main", command)
            self.assertFalse(self.queued().exists())

        with self.subTest(queue="zone notice with an explicit default pull"):
            _ = self.queued().write_text(json.dumps({"zone": "zone", "text": "Zone changed", "since": "2026-11-01",
                "reason": "offline", "pulls": [{"kind": "settings", "mac": "~/.claude", "source": str(self.checkout)}]}))
            before = len(self.log("ssh.log"))
            shown = self.run_zone()
            self.assertEqual(shown.returncode, 0, shown.stderr)
            calls = self.log("ssh.log")[before:]
            self.assertEqual(sum("git fetch -q --no-write-fetch-head" in call[-1] for call in calls), 1)
            self.assertIn("broadcast.py", calls[-1][-1])
            self.assertFalse(self.queued().exists())

    def test_a_skipped_mac_recipient_keeps_the_zone_notice_pending(self) -> None:
        _ = (self.fakes / "OFFLINE").write_text("", encoding="utf-8")
        _ = self.run_zone("set", "Curacao")
        (self.fakes / "OFFLINE").unlink()
        skipped = self.fakes / "SKIP_BROADCAST"
        _ = skipped.write_text("", encoding="utf-8")
        shown = self.run_zone("drain", "--pulled", "~/.claude")
        self.assertIn("its message still waits: 1 sent", shown.stdout)
        self.assertIn("Build: Mac [session:build] - skipped: inside the repeat window", shown.stdout)
        self.assertTrue(self.queued().exists())
        skipped.unlink()
        self.assertIn("mac: took the America/Curacao change", self.run_zone().stdout)
        self.assertFalse(self.queued().exists())

    def test_a_mac_broadcast_that_fails_or_gives_no_exit_code_keeps_the_zone_notice_pending(self) -> None:
        _ = (self.fakes / "OFFLINE").write_text("", encoding="utf-8")
        _ = self.run_zone("set", "Curacao")
        (self.fakes / "OFFLINE").unlink()
        for name in ("FAIL_BROADCAST", "NO_EXIT_CODE"):
            with self.subTest(name=name):
                (self.fakes / name).touch()
                shown = self.run_zone("drain", "--pulled", "~/.claude")
                self.assertIn("its message still waits: 1 sent; broadcast.py: ", shown.stdout)
                self.assertTrue(self.queued().exists())
                (self.fakes / name).unlink()

    def test_a_promotion_that_pulled_the_mac_sends_only_the_message(self) -> None:
        _ = (self.fakes / "OFFLINE").write_text("", encoding="utf-8")
        _ = self.run_zone("set", "Curacao")
        (self.fakes / "OFFLINE").unlink()
        before = len(self.log("ssh.log"))
        drained = self.run_zone("drain", "--pulled", "~/.claude")
        self.assertIn("mac: took the America/Curacao change", drained.stdout)
        calls = self.log("ssh.log")[before:]
        self.assertEqual(len(calls), 1)
        self.assertIn("broadcast.py", calls[0][-1])
        self.assertEqual(self.run_zone("drain", "--pulled", "~/.claude").stdout, "")

        with self.subTest(pulled="~/custom checkout"):
            _ = (self.fakes / "OFFLINE").write_text("")
            _ = self.run_zone("set", "Paris")
            before = self.queued().read_bytes()
            drained = self.run_zone("drain", "--pulled", "~/custom checkout")
            self.assertEqual(drained.returncode, 0, drained.stderr)
            self.assertEqual(self.queued().read_bytes(), before)
            (self.fakes / "OFFLINE").unlink()
            drained = self.run_zone("drain", "--pulled", "~/custom checkout")
            self.assertEqual(drained.returncode, 0, drained.stderr)
            self.assertIn("broadcast.py", self.log("ssh.log")[-1][-1])
            self.assertFalse(self.queued().exists())

    def test_an_ambiguous_name_changes_nothing(self) -> None:
        result = self.run_zone("set", "AST")
        self.assertEqual(result.returncode, 2)
        self.assertIn("zone: 'AST' is the label of", result.stderr)
        self.assertEqual((self.checkout / "config/user_zone.conf").read_text(encoding="utf-8"), CONF_TEXT)
        self.assertEqual(self.log("ssh.log") + self.log("broadcast.log"), [])

    def test_a_waiting_zone_set_again_adds_one_row_to_main(self) -> None:
        conf = self.checkout / "config/user_zone.conf"
        head = self.git(self.checkout, "rev-parse", "HEAD")
        with mock.patch.dict(os.environ, self.env, clear=True), redirect_stdout(io.StringIO()):
            self.assertEqual(zone.set_zone("Curacao"), 0)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), head)
        self.assertIn("zone=America/Curacao", conf.read_text())
        retried = self.run_zone("set", "Curacao")
        self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
        self.assertIn("was: the same; nothing to change", retried.stdout)
        self.assertNotIn("main: waiting", retried.stdout)
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertEqual(live_settings.publish(self.checkout, wait=True), ["main: pushed", "mac: pulled"])
        self.assertEqual(self.git(self.checkout, "show", "origin/main:config/user_zone.conf"),
                         CONF_TEXT.replace(INITIAL_ZONE, "America/Curacao"))
        self.assertEqual(self.git(self.checkout, "rev-list", "--count", f"{head.strip()}..origin/main").strip(), "1")
        self.assertEqual(self.git(self.checkout, "log", "-1", "--format=%s").strip(),
                         "zone(America/Curacao): set with /zone (AST)")
        self.assertNotIn("config/user_zone.conf", self.git(self.checkout, "status", "--short"))

    def test_the_same_zone_again_makes_no_commit(self) -> None:
        head = self.git(self.checkout, "rev-parse", "HEAD")
        # This check starts the script itself, so the command line start keeps its test.
        result = self.run_zone_line("set", INITIAL_ZONE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("was: the same; nothing to change", result.stdout)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), head)

    def test_the_zone_publication_carries_a_previous_tune_commit_before_pulling_the_mac(self) -> None:
        other = self.checkout / "config/example.conf"
        _ = other.write_text("# range: 1..10\namount=3\n")
        _ = self.git(self.checkout, "add", str(other))
        _ = self.git(self.checkout, "commit", "-qm", "tune(example): amount 2 -> 3")
        result = self.run_zone("set", "Curacao")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        with mock.patch.dict(os.environ, self.env, clear=True):
            _ = live_settings.publish(self.checkout, wait=True)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"),
                         self.git(self.checkout, "rev-parse", "origin/main"))
        self.assertEqual(self.git(self.checkout, "show", "origin/main:config/example.conf"),
                         "# range: 1..10\namount=3\n")
        self.assertIn("git fetch -q --no-write-fetch-head", self.log("ssh.log")[1][-1])

    def test_unrelated_local_work_keeps_the_zone_live_and_does_not_pull_the_mac(self) -> None:
        _ = self.git(self.checkout, "add", "other.txt")
        _ = self.git(self.checkout, "commit", "-qm", "unrelated work")
        remote = self.git(self.checkout, "rev-parse", "origin/main")
        head = self.git(self.checkout, "rev-parse", "HEAD")
        result = self.run_zone("set", "Curacao")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("main: waiting; the next merge or the notes timer adds this row", result.stdout)
        self.assertIn("zone=America/Curacao", (self.checkout / "config/user_zone.conf").read_text())
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), head)
        self.assertEqual(self.git(self.checkout, "rev-parse", "origin/main"), remote)
        (write,) = self.log("ssh.log")
        self.assertIn("live_settings.py", write[-1])
        self.assertFalse(self.queued().exists())

    def test_zone_uses_the_live_settings_time_limits(self) -> None:
        original_run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        observed: dict[str, list[float | None]] = {}
        missing_tip: list[str] = []

        def subcommand(command: list[str]) -> str:
            """Skip `git -C <checkout>` and the global options before the Git command."""
            words = command[3:]
            while words and words[0].startswith("-"):
                words = words[2:] if words[0] == "-c" else words[1:]
            return words[0] if words else ""

        def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            timeout = cast(float | None, options.get("timeout"))
            name = subcommand(command) if command[0] == "git" else ""
            if name in ("fetch", "ls-remote", "push"):
                observed.setdefault(name, []).append(timeout)
            elif name == "cat-file" and not missing_tip:
                # The zone fetch already has the advertised tip; report it missing once so the land fetches its SHA.
                missing_tip.append(command[-1])
                return subprocess.CompletedProcess(command, 1, "", f"fatal: Not a valid object name {command[-1]}")
            elif command[0] == self.env["ZONE_SSH"]:
                observed.setdefault("ssh", []).append(timeout)
            return original_run(command, **options)

        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(subprocess, "run", side_effect=run):
            status = zone.set_zone("Curacao")
            _ = live_settings.publish(self.checkout, wait=True)
        self.assertEqual(status, 0)
        self.assertEqual(len(missing_tip), 1)
        self.assertEqual(observed, {"fetch": [10, 10], "ls-remote": [10], "push": [10], "ssh": [10, 20]})
        self.assertIn("LIVE_SETTINGS_SAVE_ORDER=1 ", self.log("ssh.log")[0][-1])

    def test_a_checkout_off_main_keeps_the_zone_live_and_its_publication_is_refused(self) -> None:
        _ = self.git(self.checkout, "switch", "-q", "-c", "work")
        result = self.run_zone("set", "Curacao")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        (write,) = self.log("ssh.log")
        self.assertIn("live_settings.py", write[-1])
        with mock.patch.dict(os.environ, self.env, clear=True), \
                self.assertRaisesRegex(main_publish.Refusal, "is on work, not main"):
            _ = live_settings.publish(self.checkout, wait=True)


if __name__ == "__main__":
    _ = unittest.main()
