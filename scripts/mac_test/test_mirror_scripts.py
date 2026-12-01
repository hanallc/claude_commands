"""Test the paths in Mac control scripts with the process selectors."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import nullcontext, redirect_stdout
from functools import cached_property
from io import StringIO
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
from typing import cast, override
import unittest
from unittest import mock

from scripts.copies import copies
from scripts.lib import build_folders, conf
from scripts.mac_test import claim_state, eligibility, mac_test, offload
from scripts.mac_test.mirror_root import MacMirrorRoot


CONFIG = Path(__file__).resolve().parents[2] / "config"

# The Mac process tools answer from a JSON table of [pid, executable, arguments, cwd] rows.
FAKE_MAC_PROCESS_TOOLS = r'''import json
import re
import sys

tool, table, arguments = sys.argv[1], sys.argv[2], sys.argv[3:]
with open(table, encoding="utf-8") as stream:
    rows = json.load(stream)
if tool == "id":
    print(501)
elif tool == "ps":
    for pid, executable, _words, _cwd in rows:
        print(pid, 501, executable)
elif tool == "lsof":
    for pid, _executable, _words, cwd in rows:
        print(f"p{pid}\nfcwd\nn{cwd}")
elif tool == "pgrep":
    pattern = re.compile(arguments[arguments.index("-f") + 1].replace("[:space:]", r"\s"))
    found = [pid for pid, _executable, words, _cwd in rows if pattern.search(" ".join(words))]
    print(*found, sep="\n")
    raise SystemExit(0 if found else 1)
'''


def command_pattern(scope: offload.MirrorScope) -> re.Pattern[str]:
    assignment = offload.mirror_selector_script(scope).splitlines()[0]
    value, = shlex.split(assignment.removeprefix("mirror_command_pattern="))
    return re.compile(value.replace("[:space:]", r"\s"))


class MirrorScriptTests(unittest.TestCase):
    @cached_property
    def settings(self) -> conf.ConfigRead:
        return conf.read(CONFIG / "mac_test.conf")

    @cached_property
    def repositories(self) -> tuple[eligibility.KnownRepository, ...]:
        return tuple(
            eligibility.KnownRepository(key.removeprefix("linux_only."))
            for key in self.settings.values() if key.startswith("linux_only.")
        )

    @cached_property
    def root(self) -> MacMirrorRoot:
        return MacMirrorRoot.read(self.settings)

    @override
    def setUp(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CONF_DIR": str(CONFIG)})))
        self.assertTrue(self.repositories)
        self.addCleanup(offload.offload_mirror_root.reset, offload.offload_mirror_root.set(self.root))

    def host_probe_script(self) -> str:
        controller = offload.ProcessController()
        reply = offload.CommandOutput(0, "free_gib=120\nhost=fixture-mac\nrc=0\n", "")
        with (mock.patch.object(offload, "record_reachable"),
              mock.patch.object(controller, "capture", return_value=reply) as capture):
            _ = offload.probe_mac_host(
                controller, eligibility.probe_settings(self.settings), "mac",
                tuple(repository.name for repository in self.repositories),
                setup_mirrors=tuple(repository.legacy_mirror_name for repository in self.repositories),
            )
        arguments = cast(Sequence[str], capture.call_args.args[0])
        return arguments[-1]

    def test_mac_control_scripts_do_not_match_mirror_selectors(self) -> None:
        self.assert_control_scripts_skip_selectors(self.repositories)

    def test_fixed_mac_control_scripts_do_not_match_mirror_selectors(self) -> None:
        folder = offload.HeldOffloadFolder(Path("/private/verify builds + output/hana/mac"))
        self.addCleanup(offload.offload_fixed_folder.reset, offload.offload_fixed_folder.set(folder))
        self.assert_control_scripts_skip_selectors(self.repositories[:1])

    def assert_control_scripts_skip_selectors(self, repositories: tuple[eligibility.KnownRepository, ...]) -> None:
        config = eligibility.read_config(self.settings.source)
        paths = [offload.remote_mirror(repository) for repository in repositories]
        patterns = [command_pattern(scope) for scope in (*repositories, offload.ALL_MIRRORS)]
        identity = claim_state.ClaimIdentity("claim", "episode", "attempt")
        fence = offload.start_fence_relative(identity, "mac").with_suffix(".lock")
        machine = "d764b59a-1a37-4c78-8a1a-9c0aa3e5962b"
        controller = offload.ProcessController()
        captured: list[str] = []

        def capture(arguments: Sequence[str], _deadline: offload.CommandDeadline) -> offload.CommandOutput:
            captured.append(arguments[-1])
            return offload.CommandOutput(0, "free_gib=120\nhost=fixture-mac\nrc=0\n", "")

        with (tempfile.TemporaryDirectory() as state,
              mock.patch.object(eligibility, "state_directory", return_value=Path(state)),
              mock.patch.object(offload, "probe_mac", return_value=offload.ProbeSnapshot(config.free_floor_gib, "mac")),
              mock.patch.object(controller, "capture", side_effect=capture)):
            self.assertEqual(offload.ensure_mac_disk_floor(
                controller, config, repositories[0], offload.ProbeSnapshot(0, "mac"),
            ), offload.MacDiskReady(config.free_floor_gib))
        floor_sweep, = captured
        scripts: dict[str, str] = {
            "host probe setup and scan": self.host_probe_script(),
            "floor sweep": floor_sweep,
            "activity": mac_test.mac_activity_script(),
            "fence setup": offload.prepare_start_fence_command(identity, "mac", machine_id_timeout=1),
            "fence cleanup": offload.clean_start_fences_command(identity, "mac"),
            "fence holder program": offload.FENCE_HOLDER_PROGRAM,
            "fence release": offload.start_fence_command(identity, "mac", settle=True, report_holders=True),
        }
        for repository in repositories:
            request = offload.OffloadRequest(
                CONFIG, repository.name, "script-test", offload.NO_RESULT_FILE, (),
                owner="verify", holder_session="fixture-session",
            )
            mirror = offload.request_remote_folder(config, request, repository)
            cleanup = offload.remote_cleanup_command(config, request, repository)
            observe = offload.leftover_check_script(repository, fence=fence, observe=True, mirror_root=self.root)
            fetch_size = offload.fetch_size_command(repository, "mac", 1, offload.FetchFolder("target/shots"))
            receiver = copies.remote_rsync(CONFIG, mirror, CONFIG / "exclude", offload.ssh_options(config.connection))
            sender = ["rsync", f"{mirror.host}:{mirror.path}/target/shots/", str(CONFIG)]
            receive_path = next(word for word in offload.mac_floor_rsync(mirror.path, receiver)
                                if word.startswith("--rsync-path="))
            send_path = next(word for word in offload.mac_floor_rsync(mirror.path, sender)
                             if word.startswith("--rsync-path="))
            repository_scripts = {
                "probe": offload.probe_script(repository),
                "observation": observe,
                "watched fence release": offload.start_fence_command(
                    identity, "mac", settle=True, report_holders=True, leftover_observation=(observe, 1.0, machine),
                ),
                "end cleanup": cleanup,
                "cleanup-only wrapper": offload.after_mac_floor_group(
                    mirror.path, copies.remote_use_command(mirror, cleanup),
                ),
                "fetch size": offload.after_mac_floor_group(mirror.path, shlex.join(["/bin/sh", "-c", fetch_size])),
                "rsync receiver": receive_path,
                "rsync sender": send_path,
                "floor removal": copies.remote_copies_command("mirror-remove", mirror, "--host", mirror.host),
            }
            scripts.update((f"{name} for {repository.name}", script) for name, script in repository_scripts.items())
            run = offload.remote_test_command(config, request, repository)
            self.assertRegex(run, command_pattern(repository))
        for name, script in scripts.items():
            with self.subTest(script=name):
                for path in paths:
                    self.assertNotIn(path, script)
                for pattern in patterns:
                    self.assertNotRegex(script, pattern)

    def activity(self, processes: Sequence[tuple[str, tuple[str, ...], str]]) -> mac_test.MacActivity:
        """Run the real activity script with a fake Mac process table: (executable, arguments, cwd) rows."""
        stubs = Path(self.enterContext(tempfile.TemporaryDirectory()))
        table = stubs / "table.json"
        _ = table.write_text(json.dumps([[100 + index, *row] for index, row in enumerate(processes)]))
        _ = (stubs / "fake_mac.py").write_text(FAKE_MAC_PROCESS_TOOLS)
        for name in ("pgrep", "lsof", "ps", "id"):
            tool = stubs / name
            _ = tool.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -I {shlex.quote(str(stubs / 'fake_mac.py'))} "
                                + f"{name} {shlex.quote(str(table))} \"$@\"\n")
            tool.chmod(0o755)
        run = subprocess.run

        def on_fake_mac(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            # The ssh call runs its script here; the process tools answer from the table.
            return run(["/bin/sh", "-c", arguments[-1]], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       check=False, timeout=10, env={**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}"})

        with mock.patch.object(subprocess, "run", side_effect=on_fake_mac):
            return mac_test.check_mac_activity(mac_test.read_config(), "fixture-mac")

    def test_activity_check_counts_only_the_runs_own_test_command(self) -> None:
        repository = self.repositories[0]
        config = eligibility.read_config(self.settings.source)
        request = offload.OffloadRequest(CONFIG, repository.name, "script-test", offload.NO_RESULT_FILE, (),
                                         owner="verify", holder_session="fixture-session")
        identity = claim_state.ClaimIdentity("claim", "episode", "attempt")
        checks = (self.host_probe_script(), mac_test.mac_activity_script(), offload.probe_script(repository),
                  offload.leftover_check_script(repository, observe=True, mirror_root=self.root),
                  offload.remote_cleanup_command(config, request, repository),
                  offload.start_fence_command(identity, "mac", settle=True, report_holders=True))
        # The lost run has no process; other runs' check commands run from the home folder.
        other_runs = [("/bin/sh", ("/bin/sh", "-c", script), "/Users/fixture") for script in checks]
        test_run = ("/bin/sh", ("/bin/sh", "-c", offload.remote_test_command(config, request, repository)),
                    "/Users/fixture")
        for processes, expected in ((other_runs, mac_test.MacIdle()), ([*other_runs, test_run], mac_test.MacActive(1, 1))):
            with self.subTest(test_run=len(processes) > len(other_runs)):
                self.assertEqual(self.activity(processes), expected)

    def test_mac_probe_child_decodes_the_original_path(self) -> None:
        lines = self.host_probe_script().splitlines()
        setup = next(line for line in lines if "prepare_mac_probe_mirrors" in line)
        program, encoded, seconds, *_ = shlex.split(setup.partition(" -c ")[2])
        requests = [shlex.split(line)[-1] for line in lines if line.startswith("test -f ")]
        paths = [offload.remote_mirror(repository) for repository in self.repositories]
        self.assertNotIn(self.root.relative, encoded)
        for path in paths:
            self.assertNotIn(path, encoded)
        with (tempfile.TemporaryDirectory() as home,
              mock.patch.object(Path, "home", return_value=Path(home)),
              mock.patch.object(build_folders, "mac_mirror_hold", return_value=nullcontext()),
              mock.patch.object(copies, "probe_remote_folder") as probe,
              mock.patch.object(sys, "argv", ["-c", encoded, seconds, *requests]),
              redirect_stdout(StringIO())):
            exec(program, {})
        self.assertEqual(probe.call_args_list, [mock.call(str(Path(home) / path)) for path in paths])
