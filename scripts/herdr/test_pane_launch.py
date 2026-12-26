"""Retain launch options and remove retired identity at caller boundaries."""
from __future__ import annotations

import unittest
import json
import os
from contextvars import Context
import tempfile
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Literal, override, cast
from unittest.mock import patch


from scripts.herdr import launch_records, pane_launch, herdr_types
from scripts.production import session_labels, staff
from scripts.production.staff_test_support import isolated_staff_file
from scripts.lib import atomic_file, legacy_identity, models_registry
from scripts.lib.test_models_registry import write_registry
from scripts.message import sessions
from scripts.agents import code_mode, pane_record, set_model
from scripts.herdr import pane_reader, foreground_test_support, herdr
from scripts.herdr.test_herdr import codex_foreground_cases
from scripts.worktree import worktree_records


class LaunchEnvironmentTests(unittest.TestCase):
    def test_a_saved_launch_names_its_program_without_the_staff_record(self) -> None:
        saved: pane_launch.StaffPaneLaunch = {
            "staff_id": "fixture-member", "pane_id": "w1:p1", "model": "", "remote_control": False, "environment": {},
            "flags_read": True, "written_at": "2026-11-11T00:00:00+00:00"}
        native: pane_launch.NativePaneLaunch = {
            "session_id": "fixture-session", "name": "fixture", "cwd": "/fixture", "kind": "codex", "pane_id": "w1:p1",
            "model": "", "remote_control": False, "environment": {}, "flags_read": True,
            "written_at": "2026-11-11T00:00:00+00:00"}
        cases: tuple[tuple[str, pane_launch.PaneLaunch, str], ...] = (
            ("staff Claude", saved, "claude"),
            ("staff Codex", {**saved, "codex_policy": []}, "codex"),
            ("named Codex without a policy", native, "codex"),
        )
        for case, entry, program in cases:
            with self.subTest(case=case):
                self.assertEqual(launch_records.launched_kind(entry), program)

    proc: Path = Path()

    @override
    def setUp(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.proc = Path(directory) / "proc"
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"HERDR_PROC": str(self.proc)})))
        _ = self.enterContext(isolated_staff_file(Path(directory) / "staff.json", {}))

    def test_producer_profile_check_in_the_environment(self) -> None:
        member = staff.StaffId("producer")
        request = pane_launch.ProducerLaunchRequest(member, member, "codex", self.proc, self.proc)
        fields = cast(dict[str, str], json.loads(request.environment({})[request.environment_key]))
        self.assertNotIn("profile_check", fields)
        for check in pane_launch.ProducerProfileCheck:
            selected = replace(request, profile_check=check)
            with self.subTest(check=check), pane_launch.producer_launch_request(selected):
                self.assertEqual(pane_launch.process_producer_launch_request(member), selected)
        fields["profile_check"] = "unknown"
        with patch.dict(os.environ, {request.environment_key: json.dumps(fields)}), self.assertRaises(ValueError):
            _ = pane_launch.process_producer_launch_request(member)

    def test_main_home_resume_skips_the_account_question_and_clears_the_numbered_home(self) -> None:
        home = self.proc.parent
        environment = pane_launch.ImplicitClaudeHome(home).environment({
            "CLAUDE_CONFIG_DIR": str(home / ".claude2"),
            "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG": "0",
        })
        self.assertEqual(environment["CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG"], "1")
        self.assertNotIn("CLAUDE_CONFIG_DIR", environment)

    def test_native_launch_translates_its_saved_folder(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        old = root / "former"
        new = root / "current"
        new.mkdir()
        entry = pane_launch.launch("w1:p1", "native-session", str(old), {}, ["claude"])
        with patch.object(worktree_records, "resolve_saved_path", return_value=new) as resolve:
            current = pane_launch.current_launch(entry, staff.StaffSnapshot(()))
        resolve.assert_called_once_with(old)
        self.assertEqual(current["cwd"], str(new))
        self.assertEqual(entry["cwd"], str(old))

    def test_retained_pane_with_unreadable_current_identity_is_not_a_shell_candidate(self) -> None:
        owner = staff.StaffRow(staff.StaffId("owner"), "unit", "other-unit", staff.STAFF_ROOT,
                               current_session=staff.StaffId("owner-native"))
        record = staff.StaffSnapshot((owner,))
        client = herdr.Herdr("fixture")
        pane: dict[str, object] = {"pane_id": "w1:p1", "workspace_id": "w1", "tab_id": "w1:t1"}
        entry = pane_launch.launch("w1:p1", owner.current_session, "/repo", {}, ["claude"])
        evidence = pane_launch.NativePaneEvidence((pane,), herdr.RowPaneScan({}, []))
        info = {"process_info": {"shell_pid": 41, "foreground_process_group_id": 42,
                                "foreground_processes": [{"pid": 42, "argv": ["claude"]}]}}
        foreground_test_support.write_argv(self.proc, 42, ["claude"])
        for error in (pane_reader.NativeRegistryUnavailable("pid 42: native registry identity is unavailable"),
                      ValueError("fixture identity is unreadable"), OSError("fixture process is unreadable"),
                      herdr_types.HerdrFailure("fixture pane is unreadable")):
            with (self.subTest(error=type(error).__name__),
                  patch.object(client, "result", return_value=info),
                  patch.object(pane_reader, "read_foreground_pane_owner", side_effect=error) as decoded):
                self.assertEqual(pane_launch.reference_panes(pane_launch.StaffLaunchReference(owner.id),
                    record, client, {"w1:p1": entry}, evidence=evidence), [])
                with self.assertRaisesRegex(pane_launch.PaneProcessUnreadable, "w1:p1:"):
                    _ = pane_launch.reference_panes(pane_launch.StaffLaunchReference(owner.id),
                        record, client, {"w1:p1": entry}, evidence=evidence, strict_retained_reads=True)
                self.assertEqual(decoded.call_count, 2)
        with (patch.object(client, "result", return_value={"process_info": {}}),
              self.assertRaisesRegex(pane_launch.PaneProcessUnreadable, "expected positive pane process ids")):
            _ = pane_launch.reference_panes(pane_launch.StaffLaunchReference(owner.id),
                record, client, {"w1:p1": entry}, evidence=evidence, strict_retained_reads=True)

    def test_retained_launch_requires_a_proved_owner(self) -> None:
        owner = staff.StaffRow(staff.StaffId("owner"), "unit", "unit", staff.STAFF_ROOT,
                               current_session=staff.StaffId("codex-native"))
        child = replace(owner, id=staff.StaffId("child"), current_session=staff.StaffId("claude-native"))
        record = staff.StaffSnapshot((owner, child))
        pane: dict[str, object] = {"pane_id": "w1:p1", "session_id": owner.current_session}
        entry = pane_launch.launch("w1:p1", owner.current_session, "/repo", {}, ["codex"], kind="codex")
        evidence = pane_launch.NativePaneEvidence((pane,), herdr.RowPaneScan({}, []))
        client = herdr.Herdr("fixture")
        native = {456: pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(owner.current_session), "start", {}),
                  457: pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(child.current_session), "start", {})}
        def read_native(pid: int, *_args: object) -> pane_reader.NativeAgentProcess:
            return native[pid]

        with codex_foreground_cases(Path("/repo")) as cases, patch.object(
                pane_reader, "native_process", side_effect=read_native):
            for case in cases:
                with self.subTest(case=case.name), patch.object(client, "result", return_value={"process_info": case.info}):
                    if case.owner_proved:
                        self.assertEqual(pane_launch.native_sessions(client, pane), {owner.current_session})
                    else:
                        with self.assertRaises(herdr_types.HerdrFailure):
                            _ = pane_launch.native_sessions(client, pane)
                    self.assertEqual(pane_launch.reference_panes(pane_launch.StaffLaunchReference(owner.id),
                        record, client, {"w1:p1": entry}, evidence=evidence), [pane] if case.owner_proved else [])

    def test_backend_detection_reads_only_the_proved_pane_owner(self) -> None:
        owner = staff.StaffRow(staff.StaffId("owner"), "unit", "unit", staff.STAFF_ROOT,
                               current_session=staff.StaffId("codex-native"))
        child = replace(owner, id=staff.StaffId("child"), current_session=staff.StaffId("claude-native"))
        pane: pane_reader.PaneIdentity = {"pane_id": "w1:p1", "workspace_id": "w1", "session_id": None}
        native = {456: pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(owner.current_session), "start", {}),
                  457: pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(child.current_session), "start", {})}
        def read_native(pid: int, *_args: object) -> pane_reader.NativeAgentProcess:
            return native[pid]

        with (codex_foreground_cases(Path("/repo")) as cases,
              patch.object(herdr, "shared_session", return_value="fixture"),
              patch.object(pane_reader.HerdrReader, "panes", return_value=[pane]),
              patch.object(pane_reader, "codex_resume_thread", side_effect=ValueError("no resume argument")),
              patch.object(pane_reader, "native_process", side_effect=read_native),
              patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive())):
            for case in cases:
                with self.subTest(case=case.name), patch.object(pane_reader.HerdrReader, "result", return_value={"process_info": case.info}):
                    pane["session_id"] = owner.current_session
                    self.assertEqual(pane_launch.native_kind(owner), "codex" if case.owner_proved else "")
                    pane["session_id"] = child.current_session
                    self.assertEqual(pane_launch.native_kind(child), "")

    def test_launch_does_not_retain_staff_environment(self) -> None:
        policy = ["--sandbox", "read-only", "-c", 'model_reasoning_effort="high"',
                  "--ask-for-approval", "never", "-c", "notice.hide_rate_limit_model_nudge=true",
                  "-c", 'service_tier="fast"', "-c", 'notify=["python3","notify.py"]']
        rows: tuple[tuple[Literal["claude", "codex"], list[str], list[str]], ...] = (
            ("claude", ["claude"], []),
            ("codex", ["codex", "--model", "sol", *policy], policy),
            ("codex", ["codex", "--sandbox=read-only", '-c=model_reasoning_effort="high"',
                       "--ask-for-approval=never", "-c", "notice.hide_rate_limit_model_nudge=true",
                       '-c=service_tier="fast"', '-c=notify=["python3","notify.py"]'], policy),
            ("codex", ["codex", "-C", "/work", "-c", 'projects={"/old"={trust_level="trusted"}}',
                       '-c=projects={"/older"={trust_level="trusted"}}', "resume", "native", "--model", "m", *policy], policy),
        )
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "panes.json"
            for kind, arguments, expected in rows:
                with self.subTest(kind=kind, arguments=arguments):
                    entry = pane_launch.launch("pane", "native", "/work", {"SHOWRUNNER_UNIT": "demo"}, arguments, kind=kind)
                    self.assertEqual(entry["environment"], {})
                    pane_launch.save(path, {"pane": entry})
                    retained = pane_launch.read_strict(path)["pane"]
                    if kind == "codex":
                        self.assertEqual(retained.get("codex_policy"), expected)
                    else:
                        self.assertNotIn("codex_policy", retained)

    def test_launch_record_keeps_the_code_mode_key(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "panes.json"
        environment = {code_mode.CODE_MODE_ENV: "1"}
        entry = pane_launch.launch("pane", "native", str(root),
                                   {**environment, "CLAUDE_CONFIG_DIR": str(root / "claude")}, ["claude"])
        pane_launch.save(path, {"pane": entry}, record=staff.StaffSnapshot(()))
        self.assertEqual(pane_launch.read_strict(path)["pane"]["environment"], environment)

    def test_shutdown_launch_removes_retired_identity_before_the_locked_launch(self) -> None:
        entry = pane_record.launch("pane", "native", "/work", {"SHOWRUNNER_UNIT": "demo"}, ["claude"])
        self.assertEqual(entry["environment"], {})

    def test_producer_publication_replaces_only_its_proved_binding(self) -> None:
        cases = ("control same pane", "move", "native reference", "different records", "interrupted records", "interrupted then unit write",
                 "wrong identity", "wrong backend", "wrong folder", "unread flags", "ended", "stale process",
                 "stale publication", "repeated publication", "requested account", "wrong requested account", "separate wrong requested account", "compaction after clear", "staff facts removed", "closed prior pane", "foreign prior pane",
                 "bound profile", "wrong model", "wrong effort", "changed owner", "fork", "changed fork source",
                 "live transfer", "wrong live transfer profile", "live request differs from default",
                 "named family", "unnamed family")
        for kind in ("claude", "codex"):
            for case in cases:
                with self.subTest(kind=kind, case=case), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    live_transfer = case in ("live transfer", "wrong live transfer profile")
                    bound = live_transfer or case in (
                        "bound profile", "wrong model", "wrong effort", "changed owner", "fork", "changed fork source")
                    staff_kind = "test_producer" if bound else "producer"
                    owner = staff.StaffRow(staff.StaffId("fixed-producer"), staff_kind, "TEST-owner", staff.STAFF_ROOT,
                        current_session=staff.StaffId("native-producer"), home=staff.SessionHome(root / "account"),
                        worktree=staff.PresentWorktree("fixture", root))
                    other = replace(owner, id=staff.StaffId("other-producer"), name="TEST-other",
                                    current_session=staff.StaffId("other-native"))
                    if case in ("fork", "changed fork source"):
                        owner = replace(owner, clone_of=staff.ProducerClone(other.id))
                    member = replace(owner, id=staff.StaffId("unit"), kind="unit", current_session=staff.StaffId("unit-native"))
                    record = staff.StaffSnapshot((owner, other, member))
                    model = "opus" if kind == "claude" else "gpt-test"
                    default = f"{kind}:{model}:high"
                    alternate = "codex:gpt-test:high" if kind == "claude" else "claude:opus:high"
                    roles = {"producer": default}
                    if case in ("live request differs from default", "named family"):
                        roles["producer"] = alternate
                    if case == "named family":
                        roles[f"producer.{owner.name}"] = default
                    if case == "unnamed family":
                        roles[f"producer.{other.name}"] = alternate
                    registry = write_registry(root / "models.conf", {"roles": roles})
                    source = root / "source.json"
                    destination = root / "destination.json" if case in ("different records", "interrupted records", "interrupted then unit write") else source
                    observation = pane_launch.launch("old", owner.id, str(root), {}, [kind], kind=kind)
                    observation["written_at"] = "2026-01-01T00:00:00+00:00"
                    retained = pane_launch.StaffPaneLaunch(pane_id="old", staff_id=owner.id,
                        model=observation["model"], remote_control=observation["remote_control"],
                        environment=observation["environment"], flags_read=observation["flags_read"],
                        ended=False, written_at=observation["written_at"])
                    if "codex_policy" in observation:
                        retained["codex_policy"] = observation["codex_policy"]
                    old: pane_launch.PaneLaunch = retained
                    if case == "native reference":
                        old = {**observation, "session_id": owner.current_session}
                    unrelated: dict[str, pane_launch.PaneLaunch] = {
                        "other": {**retained, "pane_id": "other", "staff_id": other.id},
                        "unit": {**retained, "pane_id": "unit", "staff_id": member.id}}
                    pane_launch.save(source, {"old": old, **unrelated})
                    target = "old" if case == "control same pane" else "new"
                    launch = observation.copy()
                    launch.update(pane_id=target, session_id=owner.current_session, kind=kind,
                                  pid=456, proc_start="current", written_at="2026-02-01T00:00:00+00:00")
                    if case == "wrong backend":
                        launch["kind"] = "codex" if kind == "claude" else "claude"
                    if case == "wrong folder":
                        launch["cwd"] = str(root / "wrong")
                    if case == "unread flags":
                        launch["flags_read"] = False
                    if case == "ended":
                        launch["ended"] = True
                    observed = pane_reader.NativeAgentProcess(
                        pane_reader.EnvironmentThread("wrong" if case == "wrong identity" else owner.current_session),
                        "old" if case == "stale process" else "current",
                        {"HERDR_PANE_ID": target, "HERDR_SESSION": destination.stem,
                         "CODEX_HOME" if kind == "codex" else "CLAUDE_CONFIG_DIR": str(
                             root / "destination-account" if case in ("requested account", "compaction after clear",
                                                                     "named family", "unnamed family",
                                                                     "live request differs from default") else root / "account")})
                    request = pane_launch.ProducerLaunchRequest(owner.id, owner.current_session, kind,
                                                               root, root / "destination-account")
                    if bound:
                        request = replace(request, home=root / "account", revision="fixture-registry-revision",
                            settings=models_registry.LaunchSettings(kind, model, "high", ""), profile_check=(
                                pane_launch.ProducerProfileCheck.LIVE_TRANSFER if live_transfer
                                else pane_launch.ProducerProfileCheck.LAUNCH_ARGUMENTS))
                    if case in ("fork", "changed fork source"):
                        request = replace(request, fork=pane_launch.ProducerForkReceipt(other.id, other.current_session,
                            owner.id, owner.current_session, 456, "current", target))
                    native_model = "another-model" if live_transfer or case == "wrong model" else model
                    effort = "low" if case == "wrong effort" else "high"
                    native_arguments = [kind, "--model", native_model,
                                        *(["-c", f'model_reasoning_effort="{effort}"'] if kind == "codex"
                                          else ["--effort", effort])]
                    latest = staff.StaffSnapshot((
                        replace(owner, current_session=staff.StaffId("new-owner-native")) if case == "changed owner" else owner,
                        replace(other, current_session=staff.StaffId("new-fork-source")) if case == "changed fork source" else other,
                        member))
                    def native_process(pid: int, family: str, reported: str = "") -> pane_reader.NativeAgentProcess:
                        del family, reported
                        return (replace(observed, identity=pane_reader.EnvironmentThread(other.current_session))
                                if pid == 999 else observed)

                    def verify_live(client: herdr.Herdr, pane: str, native: str,
                                    settings: models_registry.LaunchSettings) -> None:
                        self.assertEqual((client.session, pane, native, settings),
                                         (destination.stem, target, owner.current_session, request.settings))
                        if case == "wrong live transfer profile":
                            raise ValueError("fixture live profile differs")

                    foreground_test_support.write_argv(self.proc, 999, [kind])
                    with (patch.object(staff, "initial_snapshot", return_value=record),
                          patch.object(staff, "local_snapshot", return_value=record),
                          patch.object(staff, "authority_snapshot", return_value=latest),
                          patch.dict("os.environ", {"CONF_DIR": str(registry.parent)}),
                          patch.object(pane_reader, "native_process", side_effect=native_process),
                          patch.object(pane_record, "process_arguments", return_value=native_arguments),
                          patch.object(set_model, "verify_live_pane_profile", side_effect=verify_live) as live_check,
                          patch.object(pane_reader.HerdrReader, "result", return_value={"process_info": {
                              "shell_pid": 998, "foreground_process_group_id": 999,
                              "foreground_processes": [{"pid": 999, "name": kind, "argv": [kind]}]}})
                          if case == "foreign prior pane" else nullcontext(),
                          patch.object(pane_reader.HerdrReader, "panes", return_value=[] if case == "closed prior pane" else
                                       [{"pane_id": "old"}]),
                          pane_launch.producer_launch_request(request)
                          if bound or case in ("requested account", "wrong requested account", "compaction after clear",
                                               "named family", "unnamed family", "live request differs from default") else nullcontext()):
                        if case == "separate wrong requested account":
                            environment = {"HERDR_PRODUCER_LAUNCH_REQUEST" + owner.id.encode().hex(): json.dumps({
                                "member": request.member, "session": request.session, "kind": request.kind,
                                "folder": str(request.folder), "home": str(request.home)})}
                            with patch.dict("os.environ", environment):
                                with self.assertRaisesRegex(ValueError, "producer publication uses another account"):
                                    Context().run(pane_launch.write, destination, launch, sources=(source, destination))
                            self.assertEqual(pane_launch.read_strict(source), {"old": old, **unrelated})
                            self.assertEqual(pane_launch.read_strict(destination),
                                             {"old": old, **unrelated} if destination == source else {})
                            continue
                        if case in ("wrong identity", "wrong backend", "wrong folder", "unread flags", "ended", "stale process",
                                    "wrong requested account", "wrong model", "wrong effort", "changed owner",
                                    "changed fork source", "wrong live transfer profile", "live request differs from default"):
                            with self.assertRaises(ValueError):
                                pane_launch.write(destination, launch, sources=(source, destination))
                            self.assertEqual(pane_launch.read_strict(source), {"old": old, **unrelated})
                            self.assertEqual(pane_launch.read_strict(destination),
                                             {"old": old, **unrelated} if destination == source else {})
                            if live_transfer:
                                live_check.assert_called_once()
                            continue
                        if case in ("interrupted records", "interrupted then unit write"):
                            publish = atomic_file.write_text_atomic
                            def interrupt(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
                                publish(path, text, new_file_mode=new_file_mode)
                                if path == destination:
                                    raise OSError("fixture interrupted publication")
                            with patch.object(atomic_file, "write_text_atomic", side_effect=interrupt):
                                with self.assertRaises(OSError):
                                    pane_launch.write(destination, launch, sources=(source, destination))
                            if case == "interrupted then unit write":
                                update = unrelated["unit"].copy()
                                update["model"] = "updated-unit-model"
                                pane_launch.write(source, update)
                                _ = update.pop("config_dir", None)
                                unrelated["unit"] = update
                        else:
                            pane_launch.write(destination, launch, sources=(source, destination))
                        if case == "compaction after clear":
                            owner = replace(owner, current_session=staff.StaffId("cleared-producer"),
                                            home=staff.SessionHome(request.home))
                            cleared_record = staff.StaffSnapshot((owner, other, member))
                            launch.update(session_id=owner.current_session, written_at="2026-03-01T00:00:00+00:00")
                            cleared_process = replace(observed, identity=pane_reader.EnvironmentThread(owner.current_session))
                            with (patch.object(staff, "initial_snapshot", return_value=cleared_record),
                                  patch.object(staff, "local_snapshot", return_value=cleared_record),
                                  patch.object(pane_reader, "native_process", return_value=cleared_process)):
                                Context().run(pane_launch.write, destination, launch, sources=(source, destination))
                        committed = pane_launch.read_strict(destination)[target]
                        if bound:
                            self.assertEqual(committed.get("profile_revision"), request.revision)
                        self.assertEqual(live_check.call_count, int(live_transfer))
                        if case == "staff facts removed":
                            self.assertEqual(set(committed) & {"session_id", "name", "cwd", "kind", "config_dir"}, set())
                        if case == "compaction after clear":
                            self.assertEqual(committed["written_at"], launch["written_at"])
                        if case == "stale publication":
                            stale = launch.copy()
                            stale.update(pane_id="old", written_at=old["written_at"])
                            pane_launch.write(source, stale, sources=(source, destination))
                        if case == "repeated publication":
                            before = destination.read_bytes()
                            pane_launch.write(destination, launch, sources=(source, destination))
                            self.assertEqual(destination.read_bytes(), before)
                    combined = {pane: entry for path in {source, destination} for pane, entry in pane_launch.read_strict(path).items()}
                    prior = ({"old": pane_launch.retained_launch(old, record)}
                             if target != "old" and case not in ("closed prior pane", "foreign prior pane") else {})
                    self.assertEqual(combined, {**unrelated, **prior, target: committed})
                    self.assertEqual(cast(pane_launch.StaffPaneLaunch, committed)["staff_id"], owner.id)

    def test_readout_keeps_a_staffed_pane_with_an_unknown_home(self) -> None:
        row = staff.StaffRow(staff.StaffId("TEST-unknown-home"), "producer", "TEST-unknown-home", staff.STAFF_ROOT,
                             current_session=staff.StaffId("TEST-unknown-home"))
        entry = pane_launch.launch("TEST-pane", row.id, "/work", {}, ["claude"])
        _ = entry.pop("config_dir", None)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "TEST-panes.json"
            entries: dict[str, pane_launch.PaneLaunch] = {}
            for index in range(3):
                current = entry.copy()
                current["pane_id"] = "TEST-pane-" + str(index)
                entries[current["pane_id"]] = current
            pane_launch.save(path, entries)
            with patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,))) as snapshot:
                self.assertIsInstance(pane_launch.config_home(entry), staff.HomeUnknown)
                snapshot.reset_mock()
                self.assertEqual(pane_launch.read_valid_entries(path), entries)
                snapshot.assert_called_once_with()
                snapshot.reset_mock()
                self.assertEqual(pane_launch.read_valid_entries(path, record=staff.StaffSnapshot((row,))), entries)
                snapshot.assert_not_called()
            self.assertEqual(pane_launch.read_strict(path), entries)
            user_home = Path(directory) / "home"
            user_home.mkdir()
            for source in ("configured", "staff", "numbered"):
                for folder in ("sessions", "archived_sessions"):
                    with self.subTest(source=source, folder=folder):
                        home = user_home / ".codex2" if source == "numbered" else Path(directory) / source
                        identity = f"{row.current_session}-{source}-{folder}"
                        transcript = home / folder / f"{identity}.jsonl"
                        transcript.parent.mkdir(parents=True, exist_ok=True)
                        transcript.touch()
                        current = replace(row, current_session=staff.StaffId(identity),
                                          home=staff.SessionHome(home) if source == "staff" else staff.HomeUnknown())
                        with (patch.dict(os.environ, {"HOME": str(user_home),
                                                      "CODEX_HOME": str(home) if source == "configured" else ""}),
                              patch.object(pane_launch, "native_kind", return_value=""),
                              patch.object(sessions, "transcript_locations", return_value=[])):
                            self.assertEqual(pane_launch.current_kind(current), "codex")

    def test_environment_boundaries_use_the_shared_identity_filter(self) -> None:
        environment = {"STAFF_ID": "old", "SHOWRUNNER_UNIT": "old", "CODEX_THREAD_ID": "native", "PATH": "/bin"}
        expected = {"CODEX_THREAD_ID": "native", "PATH": "/bin"}
        self.assertEqual(legacy_identity.without_legacy_identity(environment), expected)
        self.assertEqual(environment["STAFF_ID"], "old")
        labels = session_labels.StaffLabels(staff.StaffSnapshot((), production=False))
        entry = pane_launch.launch("pane", "native", "/work", {}, ["claude"])
        entry["environment"] = environment
        with (patch.object(legacy_identity, "without_legacy_identity", return_value=expected) as remove,
              patch.object(sessions, "read_session", return_value=sessions.UnreadableSessionRecord.FOUND)):
            self.assertEqual(pane_launch.RecordedLabels().resolve(1, environment), expected)
            self.assertEqual(labels.environment(environment, "native"), expected)
            self.assertEqual(pane_record.without_legacy_identity(entry)["environment"], expected)
            self.assertEqual(pane_reader.child_environment(environment), expected)
        self.assertEqual(remove.call_count, 4)

        member = staff.StaffRow(staff.StaffId("fixture-unit"), "unit", "fixture-unit", staff.STAFF_ROOT,
                                current_session=staff.StaffId("fixture-native"),
                                ownership=staff.RecordedOwnership(1, "codex", "fixture", fenced=True))
        live_environment = {**expected, "CLAUDE_CODE_SESSION_ID": member.current_session}
        for row, assigned in ((member, live_environment),
                              (replace(member, name="i1716-00e4a339-5-unit"), live_environment),
                              (replace(member, kind="test_unit"), {"PATH": "/bin"})):
            with self.subTest(kind=row.kind, name=row.name):
                labels = session_labels.StaffLabels.for_record(staff.StaffSnapshot((row,)))
                self.assertEqual(labels.environment(environment, member.current_session), assigned)


if __name__ == "__main__":
    _ = unittest.main()
