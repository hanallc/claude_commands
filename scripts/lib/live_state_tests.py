"""Check test source for access to live machine state."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import ast
from concurrent.futures import ProcessPoolExecutor
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
import os
import posixpath
import re
import shlex
from typing import final

from scripts.lib.ast_walk import child_nodes, walk_nodes


class Access(Enum):
    HOME = "reads a live home or build folder"
    PROCESS = "reads a process outside the fixture"
    CONFIG = "reads live configuration"
    SERVICE = "uses a live user service or socket"
    STATE = "reads a live state file"
    TEMPORARY = "reads the inherited temporary folder"
    STAFF = "reads the live staff file"
    CGROUP_WRITE = "writes to the live cgroup filesystem"
    TARGET_CLAIM = "uses a live target claim"
    SIGNAL = "signals a process without fixture ownership"
    BUILD_WRITE = "writes under the live /build root"


class Origin(Enum):
    HOME = "caller home"
    BUILD = "live build root"
    CONFIG = "machine configuration path"
    CGROUP = "live cgroup root"
    PROC = "live process files"
    OWNED_PROC = "process files of the runner or its fixture child"
    STATE = "caller state"
    STAFF = "caller staff file"
    TEMPORARY = "inherited temporary folder"
    PRIVATE = "private fixture path"
    CHILD = "fixture child"
    CHILD_RESULT = "result of a fixture command"
    FORK_CONTEXT = "multiprocessing context that uses fork"
    UNSTARTED_CHILD = "fork child before start"
    FORK_FIXTURE = "fixture that starts and reaps fork children"
    CHILD_FACTORY = "fixture process constructor"
    PID = "positive fixture PID"
    POSITIVE_PID = "positive PID before direct-child proof"
    SELF_PID = "PID of the test process"
    GROUP_NUMBER = "numeric process group without a retained handle"
    TARGET_STATE = "target claim state root"
    FORK_RESULT = "fork result before the parent-side check"
    CHILD_PID_PIPE = "fixture pipe that carries started child PIDs"
    PROCESS_REPORT = "data from a fixture child"
    UNOWNED_PID = "process identifier without fixture proof"
    PIDFD = "fixture PID descriptor"
    UNIT = "fixture systemd unit name"
    ADMISSION_FIXTURE = "fixture that provides a private admission root"
    QUEUE_FIXTURE = "fixture that starts private queue scopes"
    SCOPE_GUARD = "fixture scope identity guard"


class Effect(Enum):
    READ = "reads only"
    PRIVATE_WRITE = "writes in a private root"
    LIVE_WRITE = "writes live state"


@dataclass(frozen=True)
class KeptPlace:
    path: str
    test: str
    access: Access
    reason: str
    effect: Effect
    statement: str = ""


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    test: str
    access: Access
    statement: str = ""

    def message(self) -> str:
        return (f"{self.path}:{self.line}: {self.test} {self.access.value}. "
                "Isolate it with a fixture or add it to KEPT_PLACES with a reason.")


def kept_sites(path: str, access: Access, effect: Effect, reason: str,
               sites: tuple[tuple[str, str], ...]) -> tuple[KeptPlace, ...]:
    return tuple(KeptPlace(path, test, access, reason, effect, statement) for test, statement in sites)


KEPT_PLACES: tuple[KeptPlace, ...] = (
    *kept_sites("scripts/agents/test_detached_wait.py", Access.PROCESS, Effect.READ,
                "Read only the children of the fixture waiter whose PID start returned.", (
        ("test_the_waiter_keeps_only_the_command_and_finishes_without_a_staff_row",
         'return Path(f"/proc/{pid}/task/{pid}/children").read_text().split()'),
    )),
    *kept_sites("scripts/agents/test_detached_wait.py", Access.PROCESS, Effect.READ,
                "Read the environment of the fixture workload whose PID the run record saved.", (
        ("test_the_waiter_keeps_only_the_command_and_finishes_without_a_staff_row",
         'received = Path(f"/proc/{saved.get(\'command_pid\')}/environ").read_bytes().decode()'),
    )),
    *kept_sites("scripts/agents/test_shutdown.py", Access.CONFIG, Effect.READ,
                "Read the shutdown fixture’s production settings.", (
        ("test_stop_selects_the_producer_process_with_duplicate_or_unreported_panes",
         'settings = conf.read("production")'),
    )),
    *kept_sites("scripts/agents/test_shutdown_cli.py", Access.TEMPORARY, Effect.READ,
                "Compare the returned checkout with the runner’s temporary parent.", (
        ("test_retire_without_a_build_cache_has_no_standing_tree_to_remove",
         'self.assertTrue(tree.is_relative_to(Path(tempfile.gettempdir())))'),
    )),
    *kept_sites("scripts/agents/test_stop_resume.py", Access.CONFIG, Effect.READ,
                "Read the fixture’s shutdown deadlines for the clock assertions.", (
        ("test_resume_reports_identity_failure_once_at_the_deadline",
         'self.assertEqual(self.clock.elapsed, conf.read("shutdown").number("start_seconds"))'),
        ("test_resume_returns_before_the_stay_window_and_detaches_its_generation",
         'self.assertLess(self.clock.elapsed, conf.read("shutdown").number("stay_seconds"))'),
        ("test_detached_stay_check_alerts_on_early_exit_without_restarting",
         'self.assertLess(self.clock.elapsed, conf.read("shutdown").number("stay_seconds"))'),
    )),
    *kept_sites("scripts/agents/test_stop_resume.py", Access.CONFIG, Effect.READ,
                "Copy the fixture configuration folder from setUp without its model registry.", (
        ("test_resume_of_a_live_target_is_an_idempotent_success",
         '_ = shutil.copytree(Path(os.environ["CONF_DIR"]), folder, ignore=shutil.ignore_patterns("models.conf"))'),
    )),
    *kept_sites("scripts/agents/test_stop_resume.py", Access.CONFIG, Effect.PRIVATE_WRITE,
                "Save, remove and restore the model registry in the fixture configuration folder from setUp.", (
        ("test_interrupted_producer_admission_reuses_its_live_native_conversation",
         'saved = registry.read_bytes()'),
    )),
    *kept_sites("scripts/lib/test_conf.py", Access.CONFIG, Effect.READ,
                "Read the repository default when no configuration folder is set.", (
        ("test_value_origin_uses_repository_for_an_absent_file",
         'origin = conf.read(file).origin("usage_stale_minutes", int)'),
    )),
    KeptPlace("scripts/lib/test_container.py", "test_gate_parent_through_bwrap", Access.SERVICE,
              "Check the AWS gate fixture’s user manager before the test starts a private scope.", Effect.READ,
              'manager = subprocess.run(["systemctl", "--user", "show", "--property=Version", "--value"],'),
    KeptPlace("scripts/lib/test_mac_wake.py", "test_the_watcher_lives_after_its_starting_service_ends", Access.SERVICE,
              "Start the fixture watcher from a oneshot service that ends; both units use the temporary queue and end.",
              Effect.PRIVATE_WRITE, "service = subprocess.run("),
    *kept_sites("scripts/notify/test_pushover.py", Access.PROCESS, Effect.READ,
                "Expect the runner's parent PID that cancel names as its default source.", (
        ("test_cancel_posts_cancel_by_tag_with_the_token_and_logs",
         '((), 0, f"parent pid {os.getppid()}"),'),
    )),
    *kept_sites("scripts/whoami/test_quota_zero_episode.py", Access.CONFIG, Effect.PRIVATE_WRITE,
                "Write the model registry in the fixture copy that CONF_DIR names.", (
        ("test_uncertain_registry_switch_keeps_the_named_route_until_the_weekly_reset",
         '_ = write_registry(conf.path("models"), base_text=REGISTRY)'),
    )),
    *kept_sites("scripts/build_queue/test_admission_client.py", Access.PROCESS, Effect.READ,
                "Use the runner’s parent PID to exercise marker and reservation mismatch checks.", (
        ("test_stale_outer_markers_do_not_refuse_admission",
         'pid = os.getppid()'),
        ("test_nested_reserved_step_refuses_before_it_can_wait",
         'pid = os.getppid()'),
        ("test_reservation_pending_release_does_not_skip_admission",
         'pid = os.getppid()'),
        ("test_in_reservation_needs_the_scope_that_the_sidecar_names",
         'pid = os.getppid()'),
    )),
    *kept_sites("scripts/build_queue/test_admission_service.py", Access.SIGNAL, Effect.PRIVATE_WRITE,
                "Kill the fake ssh child that the service under test started; the child sends its PID on the test socket.", (
        ("test_close_blocks_later_ssh_while_stopping_an_earlier_child",
         'signal.pidfd_send_signal(descriptor, signal.SIGKILL)'),
        ("test_close_ends_the_guest_probe_ssh_child",
         'signal.pidfd_send_signal(descriptor, signal.SIGKILL)'),
        ("test_close_ends_the_live_floor_sweep_and_releases_its_lock",
         'signal.pidfd_send_signal(descriptor, signal.SIGKILL)'),
    )),
    *kept_sites("scripts/build_queue/test_mac_run.py", Access.PROCESS, Effect.READ,
                "Use the runner’s parent PID to check that the claim rejects a different holder.", (
        ("test_claim_held_names_only_the_exact_guest_claim_holder",
         'self.assertFalse(mac_run.claim_held("mac", claim.claim_id, os.getppid(), start.start))'),
    )),
    *kept_sites("scripts/build_queue/test_queue_place.py", Access.PROCESS, Effect.READ,
                "Read process existence to check the stale private slice sweep.", (
        ("test_sweep_stops_only_empty_slices_of_ended_test_processes",
         'if not owner.isdigit() or Path(f"/proc/{owner}").exists():'),
    )),
    *kept_sites("scripts/build_queue/test_queue_place.py", Access.PROCESS, Effect.READ,
                "Read the cgroup of the wrapper that reports its PID at the fixture barrier.", (
        ("test_holder_death_before_scope_publication_prevents_program_execution",
         'cgroup = Path(f"/proc/{wrapper_pid}/cgroup").read_text()'),
    )),
    *kept_sites("scripts/build_targets/test_mac_linux.py", Access.CONFIG, Effect.READ,
                "Read the machine ID to compare the guest fixture’s identity.", (
        ("test_guest_checkout_ignores_cd_output_in_the_probe_and_guard",
         "expected = mac_linux.GuestCheckoutIdentity(Path('/etc/machine-id').read_text().strip(),"),
        ("test_guest_reconciliation_refuses_a_new_guest_behind_the_same_alias",
         "actual = Path('/etc/machine-id').read_text().strip()"),
        ("test_armed_attempt_record_round_trip",
         "'machine_id': Path('/etc/machine-id').read_text(encoding='ascii').strip(),"),
    )),
    *kept_sites("scripts/build_targets/test_mac_linux.py", Access.PROCESS, Effect.READ,
                "Read kernel process state to check that the fixture descendants have ended.", (
        ("test_a_stopped_natedev_side_ends_the_guest_run_with_no_cleanup",
         "for entry in Path('/proc').iterdir():"),
        ("test_the_link_watcher_ends_with_the_run_and_leaves_no_process",
         "for entry in Path('/proc').iterdir():"),
    )),
    *kept_sites("scripts/build_targets/test_mac_linux.py", Access.PROCESS, Effect.READ,
                "Read the kernel boot ID to give the fixture records the current boot identity.", (
        ("test_cleanup_cancels_an_attempt_before_it_takes_the_lock",
         "boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()"),
        ("test_armed_attempt_record_round_trip",
         "'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text(encoding='ascii').strip(),"),
    )),
    *kept_sites("scripts/copies/test_copy_order_verify.py", Access.PROCESS, Effect.READ,
                "Check the command line of the launcher that reports its PID on the fixture socket.", (
        ("test_cargo_keeps_the_folder_after_its_launcher_dies",
         'arguments = (Path("/proc") / launcher / "cmdline").read_text().split("\\0")'),
    )),
    *kept_sites("scripts/copies/test_copy_order_wait.py", Access.PROCESS, Effect.READ,
                "Measure Pss for the launcher and its child while the fixture keeps the command active.", (
        ("test_copy_wait_preserves_failure_and_stop_statuses",
         'rollup = Path(f"/proc/{pid}/smaps_rollup").read_text()'),
    )),
    *kept_sites("scripts/copies/test_copy_order_verify.py", Access.PROCESS, Effect.READ,
                "Read a file from the checkout created by the copy fixture.", (
        ("test_older_commit_admits_a_package_absent_from_the_current_checkout",
         'self.assertIn(\'name = "sample"\', (checkout / "Cargo.toml").read_text())'),
    )),
    *kept_sites("scripts/copies/test_copy_order_remote.py", Access.PROCESS, Effect.READ,
                "Read a file from the checkout created by the copy fixture.", (
        ("test_remote_grant_source_key_matches_the_prepared_copy",
         'content = (executed / "src/lib.rs").read_text()'),
    )),
    *kept_sites("scripts/copies/test_live_roots_guard.py", Access.CONFIG, Effect.READ,
                "Reads the caller's build_folders configuration before setting CONF_DIR.", (
        ("test_copy_operations_and_cleanup_use_only_private_roots",
         'values = conf.read_or_repository("build_folders").values()'),
    )),
    *kept_sites("scripts/copies/test_live_roots_guard.py", Access.TEMPORARY, Effect.READ,
                "Reads the caller’s temporary root so the assertion can exclude it.", (
        ("test_copy_operations_and_cleanup_use_only_private_roots",
         'build_folders.inherited_temporary_parent(), remote_copy_records.remote_registry(),'),
    )),
    *kept_sites("scripts/direct/test_end_session.py", Access.TEMPORARY, Effect.READ,
                "Compare the returned checkout with the runner’s temporary parent.", (
        ("test_end_keeps_a_standing_tree_without_a_build_cache",
         'self.assertTrue(tree.is_relative_to(Path(tempfile.gettempdir())))'),
    )),
    *kept_sites("scripts/direct/test_verify_hold_signals.py", Access.PROCESS, Effect.READ,
                "Check that the waiter and log readers from the verify fixture have ended.", (
        ("test_sigint_before_placement_pid_is_saved_reaps_the_waiter",
         'self.assertFalse(Path(f"/proc/{placement_pid}").exists())'),
        ("test_hup_reaps_log_readers_when_the_output_pipe_is_full",
         'self.assertTrue(all(not Path(f"/proc/{pid}").exists() for pid in readers))'),
    )),
    *kept_sites("scripts/direct/test_verify_hold_signals.py", Access.PROCESS, Effect.READ,
                "Find the helper coprocess among the children of the fixture verify shell.", (
        ("test_group_signal_that_bash_drops_still_ends_the_step_wait",
         'for child in Path(f"/proc/{shell}/task/{shell}/children").read_text().split():'),
        ("test_group_signal_that_bash_drops_still_ends_the_step_wait",
         'if b"verify_helper.py" in Path(f"/proc/{child}/cmdline").read_bytes():'),
    )),
    *kept_sites("scripts/direct/test_verify_token_renew.py", Access.PROCESS, Effect.READ,
                "Reads the runner parent's PID for a rejected renewal.", (
        ("test_renew_requires_the_matching_holder_pid",
         'wrong = self.board(board, "renew", "same", "cargo", "--pid", str(os.getppid()), "--hold", "30")'),
    )),
    *kept_sites("scripts/direct/test_verify_tree_cancel_lint.py", Access.PROCESS, Effect.READ,
                "Read the commands in the verify fixture’s process group.", (
        ("test_command_group_term_removes_lint_memory_wait_and_all_verify_processes",
         '"argv": Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\\0", b" ").decode(errors="replace")})'),
    )),
    *kept_sites("scripts/hana_shot/test_hana_shot.py", Access.TEMPORARY, Effect.READ,
                "Check that the diagnostic names the temporary parent of the fixture launch.", (
        ("test_launch_record_without_binary_shuts_down_and_allows_a_new_launch",
         'self.assertIn(str(Path(tempfile.gettempdir())), line)'),
        ("test_partial_launch_record_shuts_down_and_allows_a_new_launch",
         'self.assertIn(str(Path(tempfile.gettempdir())), line)'),
    )),
    *kept_sites("scripts/herdr/test_detection_rules.py", Access.HOME, Effect.READ,
                "Reads the downloaded Claude rules under ~/.local/state/herdr.", (
        ("test_a_dialog_under_a_stray_rule_reads_blocked",
         '_ = override_file.write_text(detection_rules.built_rules(LIVE_REMOTE.read_text(encoding="utf-8")),'),
        ("test_a_plain_dialog_and_an_idle_box_keep_their_states",
         '_ = override_file.write_text(detection_rules.built_rules(LIVE_REMOTE.read_text(encoding="utf-8")),'),
    )),
    *kept_sites("scripts/lib/test_build_folders_bwrap.py", Access.PROCESS, Effect.READ,
                "Read the host process list to check for a process with a different owner.", (
        ("test_foreign_lease_owner_case_skips_when_no_foreign_process_is_visible",
         'for process in Path("/proc").iterdir():'),
    )),
    *kept_sites("scripts/lib/test_build_folders_bwrap.py", Access.PROCESS, Effect.READ,
                "Stats the host's /proc/1 and probes permission to signal PID 1.", (
        ("test_keeps_a_folder_with_a_foreign_lease_owner",
         'for process in Path("/proc").iterdir():'),
    )),
    *kept_sites("scripts/lib/test_process_group.py", Access.PROCESS, Effect.READ,
                "Read the status of a child that the process group fixture started.", (
        ("test_a_finished_command_returns_at_once_and_leaves_no_child",
         'state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True,'),
        ("test_a_timeout_stops_the_command_and_its_child",
         'state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True,'),
    )),
    *kept_sites("scripts/lib/test_testing_folders.py", Access.TEMPORARY, Effect.READ,
                "Check that the context restores the runner’s temporary parent.", (
        ("test_the_context_resets_tempfile_and_restores_the_callers_environment",
         'self.assertEqual(tempfile.gettempdir(), str(path))'),
    )),
    *kept_sites("scripts/lint/test_memory_test_support.py", Access.TEMPORARY, Effect.READ,
                "Use the temporary parent itself in a refusal test.", (
        ("test_a_folder_inside_a_repository_or_outside_the_temporary_root_is_refused",
         'commit_config_fixture(Path(tempfile.gettempdir()) / "build_admission.conf")'),
    )),
    *kept_sites("scripts/mac_test/test_abandoned_sessions.py", Access.PROCESS, Effect.READ,
                "Read the folder, descriptors and command of the recorder that the fixture started.", (
        ("test_recorder_releases_listed_lease_before_python_starts",
         'self.assertEqual((proc / "cwd").readlink(), Path("/"))'),
        ("test_recorder_releases_listed_lease_before_python_starts",
         'open_paths = [fd.readlink() for fd in (proc / "fd").iterdir()]'),
        ("test_recorder_releases_listed_lease_before_python_starts",
         'command_line = subprocess.run('),
    )),
    *kept_sites("scripts/mac_test/test_copy_watch.py", Access.PROCESS, Effect.READ,
                "Check that the fixture’s recorded process has ended.", (
        ("test_copy_failure_first_stops_the_natedev_group_and_wins",
         'if pid_file.exists() and Path("/proc", pid_file.read_text()).exists():'),
        ("test_parent_already_exited_before_watcher_initializes",
         'if pid_file.exists() and Path("/proc", pid_file.read_text()).exists():'),
        ("test_parent_killed_ends_the_watcher_at_once",
         'if pid_file.exists() and Path("/proc", pid_file.read_text()).exists():'),
        ("test_parent_killed_stops_a_running_copy",
         'if pid_file.exists() and Path("/proc", pid_file.read_text()).exists():'),
    )),
    *kept_sites("scripts/mac_test/test_mac_queue_run.py", Access.PROCESS, Effect.READ,
                "Find the watcher with the fixture queue process as its parent.", (
        ("test_a_caller_watch_failure_after_ready_stops_the_queue_group",
         'processes = subprocess.check_output(["ps", "-axo", "pid=,ppid=,args="], text=True,'),
    )),
    *kept_sites("scripts/mac_test/test_mac_queue_run.py", Access.CONFIG, Effect.READ,
                "Read the scratch lifetime from the Mac queue fixture’s configuration.", (
        ("test_smoke_rejects_a_disconnect_before_status",
         'expiry = now + conf.read("scratch").whole("default_life_seconds")'),
    )),
    *kept_sites("scripts/message/test_failed_lookup.py", Access.PROCESS, Effect.READ,
                "Reads the runner parent's command with ps.", (
        ("test_notice_uses_the_staff_parent_or_configured_owner",
         'caller = subprocess.run(["ps", "-ww", "-p", str(os.getppid()), "-o", "command="],'),
    )),
    *kept_sites("scripts/message/test_process_test_support.py", Access.PROCESS, Effect.READ,
                "Check that the process fixture reaped its child or descendant.", (
        ("test_cleanup_reaps_a_detached_grandchild_after_its_parent_exits",
         'self.assertFalse(Path(f"/proc/{descendant}").exists())'),
    )),
    *kept_sites("scripts/message/test_repeat_guard.py", Access.PROCESS, Effect.READ,
                "Read the status of a process started by the fixture delivery supervisor.", (
        ("test_notice_supervisor_kills_real_delivery_child_and_grandchild",
         'status = subprocess.run(["ps", "-p", pid, "-o", "stat="], text=True, capture_output=True, check=False)'),
    )),
    *kept_sites("scripts/message/test_roster.py", Access.PROCESS, Effect.READ,
                "Reads the runner parent's PID for a session record.", (
        ("test_transferred_director_keeps_its_new_production_without_a_new_document_row",
         'self._write_session(str(os.getppid()), "receiving-runner", "522e6367-86e1-5829-ada8-2c71b5c28c97", self.home / "receiving",'),
        ("test_transferred_director_keeps_its_new_production_without_a_new_document_row",
         'pid=os.getppid())'),
    )),
    *kept_sites("scripts/message/test_roster.py", Access.PROCESS, Effect.READ,
                "Reads the runner parent's PID for relay records.", (
        ("test_a_recorded_relay_is_absent_even_without_its_entrypoint",
         'status="relaying", updated=9, entrypoint="", pid=os.getppid())'),
        ("test_a_recorded_relay_is_absent_even_without_its_entrypoint",
         'write_relay_record(self.root / "state/message", os.getppid(), "free-claude")'),
    )),
    *kept_sites("scripts/message/test_roster.py", Access.PROCESS, Effect.READ,
                "Use the runner’s parent PID in the synthetic director record.", (
        ("test_codex_thread_labels_equal_full_roster_without_mocking_readers",
         'for pid, sid, name in ((os.getppid(), self.director_id, "report-director"),'),
        ("test_twenty_run_lookup_is_well_inside_the_cli_budget",
         'for pid, sid, name in ((os.getppid(), self.director_id, "report-director"),'),
        ("test_codex_thread_labels_equal_full_roster_without_mocking_readers",
         'self.process(os.getppid(), 991099, ["claude"],'),
        ("test_twenty_run_lookup_is_well_inside_the_cli_budget",
         'self.process(os.getppid(), 991099, ["claude"],'),
    )),
    *kept_sites("scripts/message/test_send.py", Access.PROCESS, Effect.READ,
                "Use the runner’s parent PID for the wrong socket owner case.", (
        ("test_delivery_refuses_an_unbound_socket_and_sends_over_the_checked_connection",
         '_, wrong = send.relay_socket(bound(os.getppid()), 2)'),
        ("test_delivery_refuses_an_unbound_socket_and_sends_over_the_checked_connection",
         '("PID mismatch", os.getppid(), (observation,), "", "failed"),'),
    )),
    *kept_sites("scripts/message/test_send.py", Access.PROCESS, Effect.READ,
                "Use the runner’s parent PID as a live supervisor that does not own the retired socket.", (
        ("test_retirement_skips_a_wrong_socket_peer_and_delivers_to_the_next_supervisor",
         'other_pid = os.getppid()'),
    )),
    *kept_sites("scripts/message/test_send.py", Access.PROCESS, Effect.READ,
                "Reads the runner parent's PID for a relay record.", (
        ("test_a_reply_to_a_relay_socket_finds_the_real_sender_while_another_relay_is_live",
         'record["pid"] = os.getppid()'),
    )),
    *kept_sites("scripts/production/test_codex_winddown.py", Access.PROCESS, Effect.READ,
                "Use the runner’s parent PID in synthetic pane records.", (
        ("test_a_unit_records_its_answer_and_start_forgets_it",
         'for name, pid in (("hana", os.getpid()), ("trunk", os.getppid())):'),
        ("test_a_unit_that_reaches_no_agents_is_told_at_once_and_only_once",
         'for name, pid in (("hana", os.getpid()), ("trunk", os.getppid())):'),
        ("test_clear_in_no_worker_mode_ends_the_wind_down_and_keeps_codex_off",
         'for name, pid in (("hana", os.getpid()), ("trunk", os.getppid())):'),
        ("test_clear_stops_every_count_and_sends_the_all_clear",
         'for name, pid in (("hana", os.getpid()), ("trunk", os.getppid())):'),
        ("test_start_and_triage_say_first_that_paid_credits_stay_on",
         'for name, pid in (("hana", os.getpid()), ("trunk", os.getppid())):'),
        ("test_start_names_no_credits_when_no_account_may_spend_them",
         'for name, pid in (("hana", os.getpid()), ("trunk", os.getppid())):'),
        ("test_start_tells_each_role_its_version_and_starts_each_showrunners_count",
         'for name, pid in (("hana", os.getpid()), ("trunk", os.getppid())):'),
        ("test_status_says_whether_a_wind_down_is_on",
         'for name, pid in (("hana", os.getpid()), ("trunk", os.getppid())):'),
        ("test_the_user_is_told_once_when_a_wind_down_reaches_no_agents",
         'for name, pid in (("hana", os.getpid()), ("trunk", os.getppid())):'),
        ("test_triage_needs_a_wind_down_and_carries_the_users_words",
         'for name, pid in (("hana", os.getpid()), ("trunk", os.getppid())):'),
        ("test_a_unit_records_its_answer_and_start_forgets_it",
         'fake_unit_host.place_process(self.environment, os.getppid(), "w1:p1")'),
        ("test_a_unit_that_reaches_no_agents_is_told_at_once_and_only_once",
         'fake_unit_host.place_process(self.environment, os.getppid(), "w1:p1")'),
        ("test_clear_in_no_worker_mode_ends_the_wind_down_and_keeps_codex_off",
         'fake_unit_host.place_process(self.environment, os.getppid(), "w1:p1")'),
        ("test_clear_stops_every_count_and_sends_the_all_clear",
         'fake_unit_host.place_process(self.environment, os.getppid(), "w1:p1")'),
        ("test_start_and_triage_say_first_that_paid_credits_stay_on",
         'fake_unit_host.place_process(self.environment, os.getppid(), "w1:p1")'),
        ("test_start_names_no_credits_when_no_account_may_spend_them",
         'fake_unit_host.place_process(self.environment, os.getppid(), "w1:p1")'),
        ("test_start_tells_each_role_its_version_and_starts_each_showrunners_count",
         'fake_unit_host.place_process(self.environment, os.getppid(), "w1:p1")'),
        ("test_status_says_whether_a_wind_down_is_on",
         'fake_unit_host.place_process(self.environment, os.getppid(), "w1:p1")'),
        ("test_the_user_is_told_once_when_a_wind_down_reaches_no_agents",
         'fake_unit_host.place_process(self.environment, os.getppid(), "w1:p1")'),
        ("test_triage_needs_a_wind_down_and_carries_the_users_words",
         'fake_unit_host.place_process(self.environment, os.getppid(), "w1:p1")'),
        ("test_a_unit_that_reaches_no_agents_is_told_at_once_and_only_once",
         'self.set_processes(f"{os.getppid()} 1 claude claude", f"40 {os.getppid()} codex codex exec task")'),
    )),
    *kept_sites("scripts/production/test_display_cells.py", Access.CONFIG, Effect.READ,
                "Reads production table widths from the caller's configuration.", (
        ("test_wrapped_rows_preserve_text_and_remove_only_empty_columns",
         'settings = conf.read_or_repository("production")'),
    )),
    *kept_sites("scripts/production/test_gate_suites_signals.py", Access.PROCESS, Effect.READ,
                "Read the state of the child that the fixture gate records.", (
        ("test_termination_signals_roll_back_and_clean_module_groups",
         'fields = Path(f"/proc/{leftover}/stat").read_text().rsplit(")", 1)[1].split()'),
    )),
    *kept_sites("scripts/production/test_hand_made.py", Access.PROCESS, Effect.READ,
                "Read kernel process state to check that the fixture child has ended.", (
        ("test_a_child_that_keeps_the_output_open_does_not_hold_the_run",
         'for entry in Path("/proc").iterdir():'),
    )),
    *kept_sites("scripts/production/test_merge_checkpoint.py", Access.PROCESS, Effect.READ,
                "Read the process files of the gate and holder PIDs that the fixture caller reports.", (
        ("test_a_stop_of_the_caller_scope_leaves_the_after_merge_gate_running",
         'self.assertFalse(Path(f"/proc/{held_text}").exists())'),
        ("test_a_stop_of_the_caller_scope_leaves_the_after_merge_gate_running",
         'self.assertIn(f"/{private}/{unit}", Path(f"/proc/{gate_text}/cgroup").read_text())'),
    )),
    *kept_sites("scripts/production/test_old_numbers_end.py", Access.CONFIG, Effect.PRIVATE_WRITE,
                "Write the producer map in the configuration folder of the investigation fixture.", (
        ("test_investigations", '_ = conf.path("producer_map").write_text('),
    )),
    *kept_sites("scripts/production/test_old_numbers_end.py", Access.STATE, Effect.READ,
                "Read the number folder in the state folder that the page fixture or the style fixture made.", (
        ("test_proposals",
         'self.assertEqual(list((record_store.state_root() / "record-ids").glob("proposal.*")), [])'),
    )),
    *kept_sites("scripts/production/test_stall_watch.py", Access.PROCESS, Effect.READ,
                "Read the state of the grandchild that the fixture sender records.", (
        ("test_sender_timeout_kills_a_grandchild_holding_the_output_pipe",
         'status = subprocess.run(["ps", "-p", str(pid), "-o", "stat="],'),
    )),
    *kept_sites("scripts/review_links/test_browser_test_support.py", Access.PROCESS, Effect.READ,
                "Read the shared memory files of the process group of a Chrome that the test starts.", (
        ("test_test_chrome_writes_no_shared_memory_file_to_dev_shm",
         'for entry in Path("/proc").iterdir():'),
    )),
    KeptPlace("scripts/review_links/test_console_shot.py", "test_term_stops_the_scope_and_removes_the_private_folder",
              Access.SERVICE, "Read only the uniquely named scope that this test started.", Effect.READ,
              'status = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True)'),
    *kept_sites("scripts/test_times/test_module_cost.py", Access.PROCESS, Effect.READ,
                "Check the state of a child that the module cost fixture starts.", (
        ("test_command_leftover_limit_names_and_stops_a_live_orphan",
         'state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]'),
        ("test_time_deadline_stops_children_forked_during_cleanup",
         'self.assertFalse(Path(f"/proc/{pid}").exists(), f"Child {pid} is still present")'),
    )),
    *kept_sites("scripts/whoami/test_quota_alert.py", Access.PROCESS, Effect.READ,
                "Uses the runner parent's PID as the initial lookup key.", (
        ("test_current_session_is_found_up_the_process_tree",
         'parent = os.getppid()'),
    )),
    *kept_sites("scripts/direct/test_verify_hold_signals.py", Access.SIGNAL, Effect.PRIVATE_WRITE,
                "Send TERM to the group of the fixture verify shell, as production senders do.", (
        ("test_interrupted_verification_removes_its_registered_call",
         'send_process_group(process.pid, signal.SIGTERM)'),
        ("test_interrupt_during_a_step_wait_records_seconds_and_removes_the_call",
         'send_process_group(process.pid, signal.SIGTERM)'),
    )),
    *kept_sites("scripts/direct/test_verify_tree_cancel_lint.py", Access.SIGNAL, Effect.PRIVATE_WRITE,
                "Send TERM to the fixture group after checking the leader's identity, group, and session.", (
        ("test_command_group_term_removes_lint_memory_wait_and_all_verify_processes",
         'send_process_group(group, signal.SIGTERM)'),
        ("test_reaping_waits_for_cleanup_before_delivering_the_saved_status",
         'send_process_group(group, signal.SIGTERM)'),
    )),
    *kept_sites("scripts/direct/test_verify_nix_shell.py", Access.SIGNAL, Effect.PRIVATE_WRITE,
                "Signal the sweep shell by its pidfd after checking that the test process is its parent.", (
        ("test_signals_remove_the_script_copy_after_verify_transfers_it",
         'signal.pidfd_send_signal(shell_fd, number)'),
    )),
    *kept_sites("scripts/lib/test_process_group.py", Access.PROCESS, Effect.READ,
                "Read the caller's parent PID to check the signal refusal.", (
        ("test_refuses_the_callers_parent",
         'parent = os.getppid()'),
    )),
    *kept_sites("scripts/lib/test_process_supervisor.py", Access.PROCESS, Effect.READ,
                "Check that the guardian reaped the PIDs that its fixture workload reports.", (
        ("test_close_handles_an_unregistered_session",
         'self.assertFalse(Path(f"/proc/{child}").exists(), "The detached child must be reaped.")'),
        ("test_close_rescans_when_a_listed_parent_forks_and_exits",
         'self.assertFalse(Path(f"/proc/{child}").exists(), "The adopted child must be reaped.")'),
        ("test_cleanup_reaps_adopted_descendants",
         'self.assertEqual([pid for pid in children if Path(f"/proc/{pid}").exists()], [])'),
        ("test_cleanup_reaps_children_with_a_low_descriptor_limit",
         'self.assertEqual([pid for pid in children if Path(f"/proc/{pid}").exists()], [])'),
        ("test_cleanup_returns_when_the_guardian_has_no_children",
         'self.assertEqual([pid for pid in children if Path(f"/proc/{pid}").exists()], [])'),
        ("test_guardian_reaps_an_adopted_child_while_the_owner_pipe_stays_open",
         'self.assertFalse(Path(f"/proc/{child}").exists())'),
    )),
    *kept_sites("scripts/mac_test/test_failed_probe_mark.py", Access.SIGNAL, Effect.PRIVATE_WRITE,
                "On macOS, stop the recovery PID from the fixture claim report.", (
        ("test_stopped_recovery_releases_its_claim_and_the_next_step_can_recover",
         'os.kill(claim.record["pid"], signal.SIGTERM)'),
    )),
    *kept_sites("scripts/mac_test/test_mac_queue_run.py", Access.SIGNAL, Effect.PRIVATE_WRITE,
                "On macOS, stop the watcher PID from the process report after checking its fixture parent.", (
        ("test_a_caller_watch_failure_after_ready_stops_the_queue_group",
         'os.kill(watchers[0], signal.SIGKILL)'),
    )),
    *kept_sites("scripts/production/test_gate_recovery.py", Access.SIGNAL, Effect.PRIVATE_WRITE,
                "Kill the gate fixture member by its pidfd; a zombie live-thread leader fails the descendant check.", (
        ("test_tests_only_sigterm_closes_the_active_record",
         'signal.pidfd_send_signal(member_fd, signal.SIGKILL)'),
        ("test_tests_only_sigterm_closes_the_active_record",
         'signal.pidfd_send_signal(member_fd, signal.SIGKILL)'),
    )),
    *kept_sites("scripts/production/test_staff_mac_copy.py", Access.SIGNAL, Effect.PRIVATE_WRITE,
                "On macOS, deliver ALRM to the PID from the fixture timeout report.", (
        ("test_timeout_kills_ssh_that_ignores_sigterm_and_releases_the_lock",
         'os.kill(int(timeout_pid.read_text()), signal.SIGALRM)'),
    )),
    *kept_sites("scripts/style/test_style_sync.py", Access.PROCESS, Effect.READ,
                "Read the state of the Git process or verifier that the lint fixture starts.", (
        ("test_lint_returns_the_verifier_result_and_removes_its_background_child",
         'return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]'),
        ("test_stopping_lint_during_copy_checkout_or_final_status_stops_git_and_releases_resources",
         'return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]'),
        ("test_lint_keeper_holds_the_directory_lease_before_verification",
         'return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]'),
    )),
    *kept_sites("scripts/style/test_style_sync.py", Access.SIGNAL, Effect.PRIVATE_WRITE,
                "On macOS, pause the verifier PID from the lint fixture report.", (
        ("test_a_stopped_verifier_is_killed_after_the_term_grace_period",
         'os.kill(verifier, signal.SIGSTOP)'),
    )),
    *kept_sites("scripts/test_times/test_coverage_overlap.py", Access.SIGNAL, Effect.PRIVATE_WRITE,
                "Kill the fixture coverage child that still holds its private lock; the child writes its PID into the lock file.", (
        ("test_macos_coverage_stops_its_child_on_sigterm",
         "os.kill(int(lock.read()), signal.SIGKILL)"),
    )),
)


ORIGINS = {
    "/build": Origin.BUILD, "/home": Origin.HOME, "/etc": Origin.CONFIG, "/sys/fs/cgroup": Origin.CGROUP,
    "/proc": Origin.PROC, "~": Origin.HOME,
}
PATH_READS = frozenset({
    "read_text", "read_bytes", "stat", "lstat", "exists", "is_file", "is_dir", "is_symlink",
    "readlink", "iterdir", "glob", "rglob", "listdir", "scandir", "access",
})
PATH_WRITES = frozenset({
    "write_text", "write_bytes", "mkdir", "makedirs", "unlink", "rmdir", "removedirs", "rmtree",
    "remove", "touch", "rename", "replace", "symlink", "symlink_to", "link", "hardlink_to",
    "chmod", "chown", "truncate", "mkfifo", "mknod", "move", "copy", "copy2", "copytree", "copyfile",
})
CONFIG_READS = frozenset({"read", "read_or_repository", "directory", "path"})
BUILD_PATHS = frozenset({
    "build_root", "unit_folder", "output_path", "main_output_path", "copy_path", "ci_path",
    "ci_folders",
})
STAFF_CALLS = frozenset({
    "staff.local_snapshot",
    "detached_runs.prune_finished", "detached_runs._prune_finished_locked", "detached_runs.command_start",
    "detached_runs.launch", "detached_runs.start",
})
STAFF_FIXTURES = frozenset({"isolated_staff_file", "supplied_snapshot", "isolated_staff_snapshot"})
CONFIG_FIXTURES = frozenset({"config_environment", "gate_isolation_environment", "private_copy_config", "copies_environment",
                             "write_server_config", "write_server_configuration"})
BUILD_ENVIRONMENTS = frozenset({"private_copy_config", "copies_environment"})
BUILD_CONTEXTS = frozenset({"fake_cargo_output_roots"})
TARGET_STATE_VARIABLES = frozenset({"BUILD_TARGETS_STATE_DIR", "MAC_TEST_STATE_DIR"})
# These fixtures install environment or staff patches during setup.
STAFF_CASES = frozenset({
    "RetireUnitFixture", "StandingCopyFixture",
    "StaffTestCase", "ShutdownTestCase", "ShutdownRepositoryFixture", "RestartTestCase",
    "WorkerPaneTests", "AddShowrunnerFixture", "AddUnitTestCase",
    "AssignClaudeLauncherFixture", "FolderRenameFixture", "ShutdownFolderRenameFixture",
    "UnitRenameFixture", "UnitTransferFixture", "UnitConfigFixture", "ProducerFixture", "ReviewPageTests",
    "MergeGateFixture", "MergeCheckpointFixture", "CheckpointMergeFixture", "StallWatchFixture",
    "LifecycleFixture", "StylePlanFixture",
    "RegistrationFixture", "ReportFixture", "ChangePageTests", "HookAssignmentFixture",
    "ReviewLinksServerFixture", "ReviewPageFixture",
    "ReviewLinksServerTests", "WorkerCommandTests", "ListPageFixture", "SendFixture",
})
CONFIG_CASES = frozenset({
    "StallWatchFixture",
    "RetireUnitFixture", "MemoryFeedFixture", "StandingCopyFixture",
    "AwsSettingsFixture", "CostFixture", "PageCostFixture", "ConfiguredTestCase", "ShutdownRepositoryFixture",
    "WorkerPaneTests", "ChangePageTests", "NixFixture", "CodexZeroEpisodeFixture", "FolderRenameFixture",
    "ReviewLinksServerFixture", "ReviewPageFixture",
    "ReviewLinksServerTests",
    "AddUnitTestCase", "VerifyStepRoutesFixture", "ReviewPageTests", "HanaSourceTests", "SeededQuotaReminderFixture",
    "ListPageFixture", "MacLinuxRouteFixture",
})
PRIVATE_CASE_PATHS = {
    "WorktreeLifecycleFixture": ("self.root", "self.home", "self.trees"),
    "StandingCopyFixture": ("self.base", "self.source"),
    **dict.fromkeys(("NixFixture", "ChangePageTests", "WorkerPaneTests", "FolderRenameFixture"),
                    ("self.root", "self.home", "self.temporary")),
    "MergeGateFixture": ("self.root",),
    "StaffTestCase": ("self.root",),
    "WorkerCommandTests": ("self.fixture.root",),
}
BINDING_CONTEXTS = frozenset({"enterContext", "enterClassContext", "enterModuleContext", "enter_context", "start"})
SIGNAL_CALLS = frozenset({"os.kill", "os.killpg", "signal.pidfd_send_signal", "send_process_group"})
SERVICES = frozenset({"systemctl", "systemd-run", "ssh", "herdr"})
# process_supervisor.launch starts a workload that its guardian ends with the test.
SPAWNS = frozenset({"subprocess.Popen", "asyncio.create_subprocess_exec", "asyncio.create_subprocess_shell",
                    "scripts.lib.process_supervisor.launch"})
SUBPROCESS_CALLS = SPAWNS | frozenset({"subprocess.run", "subprocess.check_output", "subprocess.check_call", "subprocess.call"})
FIXTURE_ENV = {
    "HOME": Access.HOME, "CONF_DIR": Access.CONFIG, "XDG_STATE_HOME": Access.STATE,
    "TMPDIR": Access.TEMPORARY, "STAFF_FILE": Access.STAFF,
}
ENV_PATHS = {
    "HOME": Origin.HOME, "XDG_STATE_HOME": Origin.STATE, "TMPDIR": Origin.TEMPORARY,
    "CONF_DIR": Origin.CONFIG, "STAFF_FILE": Origin.STAFF,
}
STATE_ROOT_ENV = {
    "record_store.state_root": "SHOWRUNNER_STATE_DIR", "showrunner_state.state_root": "SHOWRUNNER_STATE_DIR",
}
ENVIRONMENT_PATH_NAMES = FIXTURE_ENV.keys() | TARGET_STATE_VARIABLES | set(STATE_ROOT_ENV.values())
CANDIDATE = re.compile(
    r"/(?:build|home|etc|proc|sys/fs/cgroup)\b|\.local/state|\bstate_(?:home|root)\b|"
    + r"\b(?:HOME|TMPDIR|CONF_DIR|STAFF_FILE|XDG_STATE_HOME|BUILD_TARGETS_STATE_DIR|MAC_TEST_STATE_DIR|gettempdir|expanduser)\b|\.home\(|"
    + r"getppid|\bkill(?:pg)?\b|pidfd_send_signal|send_process_group|signal_descendant|\bconf\.(?:read|path|directory)|"
    + r"\b(?:local_snapshot|prune_finished|command_start|CGROUP_ROOT)\b|"
    + r"systemctl|systemd-run|state_paths|\bunowned\b|['\"](ssh|herdr)['\"]|\.connect\(|build_folder_claim_lock|"
    + r"\b(?:build_root|unit_folder|copy_path|output_path|detached_runs\.launch)\b"
)
CHECKED_CALLS = PATH_WRITES | PATH_READS | CONFIG_READS | BINDING_CONTEXTS | BUILD_CONTEXTS | frozenset({
    "kill", "killpg", "pidfd_send_signal", "send_process_group", "signal_descendant", "getppid", "connect", "connect_ex",
    "hold_named_lock", "open", "remove_build_folder", "build_folder_claim_lock", "unit_allocation_lock",
    "build_folder_creation", "sweep_temporary_build_folders", "create_build_folder", "gettempdir",
    "inherited_temporary_parent", "write_text_atomic", "atomic_sample",
    "write_config_fixture", "use_private_scope", "set_up_fixture", "setUp", "release_removed_folder",
    "config_environment",
    "command_start", "addCleanup", "callback", "moment_fixture", "set_up_review", "update", "stop_slice", "stop_scope",
    "guarded_write", "close", "wait", "append", "unowned", "patch", "object", "state_paths", "ssh_target_state_directory",
    "build_targets_state_root", "waitpid", "write_private_build_roots", "command_claim", "command_release",
})
NO_BINDINGS: frozenset[str] = frozenset()
type Function = ast.FunctionDef | ast.AsyncFunctionDef
type Origins = frozenset[Origin]
type SetupStep = Function | str


@final
@dataclass(eq=False)
class SavedPath(ast.expr):
    """Keep the path facts from the time an environment saves a value."""

    origins: Origins
    token: str
    private_parent: bool = False


PROCESS_ORIGINS = frozenset({
    Origin.CHILD, Origin.PID, Origin.PIDFD, Origin.FORK_RESULT, Origin.PROCESS_REPORT, Origin.UNOWNED_PID,
    Origin.POSITIVE_PID, Origin.SELF_PID, Origin.GROUP_NUMBER,
})


def alternatives(values: Iterable[Origins]) -> Origins:
    choices = tuple(values)
    result = frozenset[Origin]().union(*choices)
    if result & PROCESS_ORIGINS and any(not choice & PROCESS_ORIGINS for choice in choices):
        result |= {Origin.UNOWNED_PID}
    return result


def proves(origins: Origins, expected: Origin) -> bool:
    return origins == frozenset({expected})


def dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{dotted(node.value)}.{node.attr}".lstrip(".")
    return ""


def string(node: ast.AST) -> str:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def literal_origin(text: str) -> Origins:
    if text.startswith("/"):
        text = posixpath.normpath(text)
    if text.startswith(("/", "~/")) and "/.local/state" in text:
        return frozenset({Origin.STATE})
    for root, origin in ORIGINS.items():
        if text == root or text.startswith(root + "/"):
            if origin is Origin.PROC and text.startswith(("/proc/self/", "/proc/thread-self/")):
                return frozenset()
            return frozenset({origin})
    return frozenset()


def joined_path_origins(base: Origins, suffix: str) -> Origins:
    if posixpath.isabs(suffix):
        return literal_origin(suffix)
    if Origin.OWNED_PROC in base and ".." in suffix.split("/"):
        base = (base - {Origin.OWNED_PROC}) | {Origin.PROC}
    normalized = posixpath.normpath(suffix)
    if normalized == ".." or normalized.startswith("../"):
        return base - {Origin.PRIVATE}
    return base


def keyword(call: ast.Call, name: str, position: int) -> ast.expr | None:
    return next((item.value for item in call.keywords if item.arg == name),
                call.args[position] if position < len(call.args) else None)


def importing(body: Iterable[ast.stmt]) -> dict[str, str]:
    names: dict[str, str] = {}
    for statement in body:
        if isinstance(statement, ast.ImportFrom) and statement.module:
            names.update({alias.asname or alias.name: f"{statement.module}.{alias.name}" for alias in statement.names})
        elif isinstance(statement, ast.Import):
            names.update({alias.asname: alias.name for alias in statement.names if alias.asname})
    return names


def short_api(target: str) -> str:
    return ".".join(target.split(".")[-2:])


@final
@dataclass
class Isolation:
    cleared_environment: bool = False
    covered: set[Access] = field(default_factory=set)
    patched: dict[str, Origins] = field(default_factory=dict)
    private_build: bool = False
    build_config_directory: str = ""
    temp_directory_cache_reset: bool = False

    def copy(self) -> Isolation:
        return Isolation(self.cleared_environment, set(self.covered), dict(self.patched),
                         self.private_build, self.build_config_directory, self.temp_directory_cache_reset)


@final
@dataclass
class Frame:
    paths: dict[str, Origins] = field(default_factory=dict)
    bindings: dict[str, ast.expr] = field(default_factory=dict)
    local_functions: dict[str, Function] = field(default_factory=dict)
    build_configurations: dict[str, bool] = field(default_factory=dict)
    values: dict[ast.AST, Origins] = field(default_factory=dict)
    isolation: Isolation = field(default_factory=Isolation)

    def copy(self) -> Frame:
        return Frame(dict(self.paths), dict(self.bindings), dict(self.local_functions),
                     dict(self.build_configurations), {}, self.isolation.copy())

    def assign(self, node: ast.expr, value: Origins) -> None:
        if isinstance(node, (ast.Tuple, ast.List)):
            for target in node.elts:
                self.assign(target, value)
        elif name := dotted(node):
            self.paths[name] = value


def functions(body: Iterable[ast.stmt]) -> dict[str, Function]:
    return {node.name: node for node in body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


@final
class TestSource:
    def __init__(self, path: str, source: str) -> None:
        self.path = path
        self.lines = source.splitlines()
        self.module = ast.parse(source, filename=path)
        self.imports = importing(self.module.body)
        self.top = functions(self.module.body)
        self.classes = {node.name: node for node in self.module.body if isinstance(node, ast.ClassDef)}
        self.method_names = set(self.top)
        for group in self.classes.values():
            self.method_names.update(functions(group.body))
        self.calls: dict[ast.AST, tuple[ast.Call, ...]] = {}
        self.targets: dict[ast.AST, str] = {}

    def target(self, node: ast.AST) -> str:
        if node in self.targets:
            return self.targets[node]
        first, _, rest = dotted(node).partition(".")
        qualified = self.imports.get(first, first)
        result = f"{qualified}.{rest}" if rest else qualified
        self.targets[node] = result
        return result

    def calls_in(self, node: ast.AST) -> tuple[ast.Call, ...]:
        if isinstance(node, (ast.Name, ast.Constant)) or not node._fields:
            return ()
        if node in self.calls:
            return self.calls[node]
        if isinstance(node, (ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return ()
        if isinstance(node, ast.Attribute):
            calls = self.calls_in(node.value)
        else:
            calls = tuple(call for child in child_nodes(node) for call in self.calls_in(child))
        if isinstance(node, ast.Call):
            target = self.target(node.func)
            last = target.rpartition(".")[2]
            passes_patch = isinstance(node.func, ast.Name) and any(
                isinstance(argument, ast.Call) and short_api(self.target(argument.func)) in {
                    "patch", "mock.patch", "patch.dict", "patch.object",
                } for argument in node.args
            )
            if (last in self.method_names or last in CHECKED_CALLS or passes_patch
                    or target in SUBPROCESS_CALLS or short_api(target) in STAFF_CALLS):
                calls = (*calls, node)
        self.calls[node] = calls
        return calls

    def scan(self) -> Iterator[Finding]:
        module = Frame()
        shared = TestCaseScan(self, self.top)
        _ = shared.block(self.module.body, module)
        _ = shared.invoke("setUpModule", module, persist=True)
        shared_setup = set(shared.found)
        for name in self.top:
            if name.startswith("test_"):
                yield from shared.test(name, module, shared_setup)
        for group in self.classes.values():
            methods, setup_steps = self.class_methods(group)
            setup = module.copy()
            case = TestCaseScan(self, methods, setup_steps)
            _ = case.invoke("setUpClass", setup, persist=True)
            case.set_up(setup)
            setup_findings = case.found | shared_setup
            if self.path == "scripts/lib/test_build_folders.py" and group.name == "BuildFolderTests":
                root = setup.isolation.patched.get("build_folders.build_root", frozenset())
                if "setUp" in methods and not setup.isolation.private_build and Origin.PRIVATE not in root:
                    yield Finding(self.path, methods["setUp"].lineno, "BuildFolderTests.setUp", Access.BUILD_WRITE)
            for name in functions(group.body):
                if name.startswith("test_"):
                    yield from case.test(name, setup, setup_findings)

    def class_methods(self, group: ast.ClassDef) -> tuple[dict[str, Function], tuple[SetupStep, ...]]:
        methods = dict(self.top)
        setup: list[SetupStep] = []
        for base in group.bases:
            name = dotted(base).rpartition(".")[2]
            if name in self.classes:
                inherited, inherited_setup = self.class_methods(self.classes[name])
                methods.update(inherited)
                setup.extend(inherited_setup)
            elif (qualified := self.target(base)).startswith("scripts."):
                setup.append(qualified)
        own_methods = functions(group.body)
        methods.update(own_methods)
        if "setUp" in own_methods:
            setup.insert(0, own_methods["setUp"])
        return methods, tuple(setup)


def case_fixture(qualified: str, frame: Frame, receiver: str = "self") -> None:
    name = qualified.rpartition(".")[2]
    if name in STAFF_CASES or qualified == "scripts.whoami.quota_alert_test_support.CodexZeroEpisodeFixture":
        frame.isolation.covered.add(Access.STAFF)
    if name in CONFIG_CASES:
        frame.isolation.covered.add(Access.CONFIG)
    if receiver:
        for path in PRIVATE_CASE_PATHS.get(name, ()):
            frame.paths[receiver + path.removeprefix("self")] = frozenset({Origin.PRIVATE})
        if name == "WorktreeLifecycleFixture":
            # The fixture prepares a mapping. Only patch.dict installs the configuration that layout_fixture writes.
            frame.bindings[receiver + ".environment"] = ast.Dict(keys=[], values=[])
    if name in {"NixFixture", "FolderRenameFixture", "VerifyStepRoutesFixture", "StandingCopyFixture"}:
        frame.isolation.private_build = True
    if name == "StandingCopyFixture":
        frame.isolation.covered.update({Access.HOME, Access.TEMPORARY})
    if name == "NixFixture":
        frame.isolation.covered.update({Access.HOME, Access.STATE})
    if name in {"StaffTestCase", "ChangePageTests", "WorkerCommandTests"}:
        frame.isolation.covered.add(Access.HOME)
    if name == "StaffTestCase":
        frame.isolation.patched["ssh"] = frozenset()
    if name == "WorkerCommandTests":
        frame.isolation.covered.update({Access.CONFIG, Access.TEMPORARY})


@final
class TestCaseScan:
    def __init__(self, source: TestSource, methods: dict[str, Function],
                 setup_steps: tuple[SetupStep, ...] = ()) -> None:
        self.source = source
        self.methods = methods
        self.found: set[tuple[int, Access]] = set()
        self.setup_steps = setup_steps
        self.setup_depth = 0
        self.active: set[str] = set()

    def set_up(self, frame: Frame) -> None:
        if self.setup_depth == len(self.setup_steps):
            return
        step = self.setup_steps[self.setup_depth]
        if isinstance(step, str):
            case_fixture(step, frame)
        else:
            self.setup_depth += 1
            _ = self.block(step.body, frame)
            self.setup_depth -= 1

    def test(self, name: str, setup: Frame, setup_findings: set[tuple[int, Access]]) -> Iterator[Finding]:
        self.found.clear()
        _ = self.invoke(name, setup.copy())
        for line, access in self.found | setup_findings:
            yield Finding(self.source.path, line, name, access, self.source.lines[line - 1].strip())

    def invoke(self, name: str, frame: Frame, arguments: tuple[ast.expr, ...] = (),
               *, persist: bool = False, deferred: bool = False) -> Origins:
        function = self.methods.get(name)
        if function is None or name in self.active:
            return frozenset()
        self.active.add(name)
        local = frame if persist else frame.copy()
        parameters = (*function.args.posonlyargs, *function.args.args)
        if parameters and parameters[0].arg in {"self", "cls"}:
            parameters = parameters[1:]
        for parameter, default in zip(parameters[-len(function.args.defaults):], function.args.defaults):
            local.bindings[parameter.arg] = default
        for parameter, default in zip(function.args.kwonlyargs, function.args.kw_defaults):
            if default is not None:
                local.bindings[parameter.arg] = default
        for parameter, argument in zip(parameters, arguments):
            origins = self.value(argument, frame)
            if deferred and Origin.PID in origins:
                origins = (origins - {Origin.PID}) | {Origin.UNOWNED_PID}
            local.paths[parameter.arg] = origins
            bound = frame.bindings.get(dotted(argument), argument)
            if isinstance(bound, ast.Constant):
                local.bindings[parameter.arg] = bound
            elif proves(origins, Origin.PRIVATE) and self.has_private_parent(argument, frame):
                local.bindings[parameter.arg] = SavedPath(origins, self.path_token(argument, frame), private_parent=True)
            else:
                _ = local.bindings.pop(parameter.arg, None)
        returned = self.block(function.body, local)
        self.active.remove(name)
        if not persist:
            frame.isolation = local.isolation
            frame.build_configurations.update(local.build_configurations)
            frame.paths.update({key: value for key, value in local.paths.items() if key.startswith("self.")})
            frame.bindings.update({key: value for key, value in local.bindings.items() if key.startswith("self.")})
        return returned

    def value(self, node: ast.AST, frame: Frame) -> Origins:
        if isinstance(node, SavedPath):
            return node.origins
        if node in frame.values:
            return frame.values[node]
        if key := dotted(node):
            if self.source.target(node) in SPAWNS:
                return frozenset({Origin.CHILD_FACTORY})
            if key in frame.paths:
                return frame.paths[key]
            name = key.removeprefix("self.")
            if name != key and f"cls.{name}" in frame.paths:
                return frame.paths[f"cls.{name}"]
            member = self.methods.get(name) if name != key else None
            if member is not None and any(dotted(decorator).rpartition(".")[2] in {"property", "cached_property"}
                                          for decorator in member.decorator_list):
                returned = self.invoke(name, frame)
                frame.paths[key] = returned
                return returned
            if key.rpartition(".")[2] == "CGROUP_ROOT":
                api = short_api(self.source.target(node))
                return frame.isolation.patched.get(api, frozenset({Origin.CGROUP}))
            if isinstance(node, ast.Attribute):
                owner = self.value(node.value, frame)
                if node.attr == "pid" and proves(owner, Origin.CHILD):
                    return frozenset({Origin.PID})
                if node.attr == "stdout" and owner in {frozenset({Origin.CHILD}), frozenset({Origin.CHILD_RESULT})}:
                    return frozenset({Origin.PROCESS_REPORT})
                if node.attr == "private_scopes" and owner == frozenset({Origin.QUEUE_FIXTURE}):
                    return frozenset({Origin.SCOPE_GUARD})
                if node.attr == "private_slice" and owner == frozenset({Origin.QUEUE_FIXTURE}):
                    return frozenset({Origin.UNIT})
                if node.attr == "root" and owner in {
                    frozenset({Origin.QUEUE_FIXTURE}), frozenset({Origin.ADMISSION_FIXTURE}),
                }:
                    return frozenset({Origin.PRIVATE})
                if node.attr in {"parent", "parents"} and Origin.PRIVATE in owner:
                    if node.attr == "parent" and self.has_private_parent(node.value, frame):
                        return owner
                    return owner - {Origin.PRIVATE}
                if node.attr in {"parent", "parents"}:
                    return owner
                if node.attr in {"name", "directory"}:
                    return owner
            return frozenset()
        if isinstance(node, ast.Constant):
            return literal_origin(string(node))
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Div, ast.Add)):
            left, right = self.value(node.left, frame), self.value(node.right, frame)
            if isinstance(node.op, ast.Div) and left == frozenset({Origin.PROC}) and (
                    right and right <= {Origin.PID, Origin.SELF_PID}):
                return frozenset({Origin.OWNED_PROC})
            destination = string(node.right)
            if isinstance(node.op, ast.Div) and destination:
                return joined_path_origins(left | right, destination) - PROCESS_ORIGINS
            return (left | right) - PROCESS_ORIGINS
        if isinstance(node, ast.JoinedStr):
            if len(node.values) == 1:
                return self.value(node.values[0], frame)
            if (2 <= len(node.values) <= 3 and string(node.values[0]) == "/proc/"
                    and self.value(node.values[1], frame) in {frozenset({Origin.PID}), frozenset({Origin.SELF_PID})}
                    and (len(node.values) == 2 or (string(node.values[2]).startswith("/")
                                                  and ".." not in string(node.values[2]).split("/")))):
                return frozenset({Origin.OWNED_PROC})
            return frozenset[Origin]().union(*(self.value(part, frame) for part in node.values)) - PROCESS_ORIGINS
        if isinstance(node, ast.FormattedValue):
            return self.value(node.value, frame)
        if isinstance(node, ast.Subscript):
            if dotted(node.value) == "os.environ":
                return self.environment_path(string(node.slice), frame)
            base = frame.bindings.get(dotted(node.value))
            if base is not None and (match := self.environment_value(
                    self.environment_mapping(base), string(node.slice))) is not None:
                return self.value(match, frame)
            owner = self.value(node.value, frame)
            if proves(owner, Origin.PROCESS_REPORT) and string(node.slice) in {"pid", "descendant", "pgid"}:
                return frozenset({Origin.PID})
            return owner
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            return alternatives(self.value(item, frame) for item in node.elts)
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            loop = frame.copy()
            for generator in node.generators:
                loop.assign(generator.target, self.value(generator.iter, loop))
            return self.value(node.elt, loop)
        if isinstance(node, ast.IfExp):
            return alternatives(self.value(item, frame) for item in (node.body, node.orelse))
        if isinstance(node, ast.Starred):
            return self.value(node.value, frame)
        if not isinstance(node, ast.Call):
            return frozenset()
        target = self.source.target(node.func)
        api = short_api(target)
        last = target.rpartition(".")[2]
        if api in frame.isolation.patched:
            return frame.isolation.patched[api]
        if api == "Path.home":
            return self.environment_path("HOME", frame)
        if target in {"os.getenv", "os.environ.get"} and node.args:
            return self.environment_path(string(node.args[0]), frame)
        if api in {"tempfile.gettempdir", "build_folders.inherited_temporary_parent"}:
            return self.environment_path("TMPDIR", frame)
        if api in {"mac_test.state_paths", "claim_state.state_paths", "target_config.ssh_target_state_directory",
                   "target_config.build_targets_state_root"}:
            resolved = keyword(node, "target", 0)
            name = string(frame.bindings.get(dotted(resolved), resolved)) if resolved is not None else "mac"
            variables = TARGET_STATE_VARIABLES
            if name:
                variables = {"MAC_TEST_STATE_DIR"} if name == "mac" else {"BUILD_TARGETS_STATE_DIR"}
            if last == "build_targets_state_root":
                variables = {"BUILD_TARGETS_STATE_DIR"}
            home = self.environment_path("HOME", frame) == frozenset({Origin.PRIVATE})
            if not (home and frame.isolation.cleared_environment) and any(
                    f"environment.{variable}" not in frame.isolation.patched for variable in variables):
                return frozenset({Origin.TARGET_STATE})
            return frozenset({Origin.PRIVATE})
        if last in {"state_home", "state_root"}:
            if api in STATE_ROOT_ENV or api == "refusal_watch.state_root":
                override = STATE_ROOT_ENV.get(api, "")
                fallback = Origin.PRIVATE if Access.HOME in frame.isolation.covered else Origin.STATE
                return frame.isolation.patched.get(f"environment.{override}", frozenset({fallback}))
            return self.environment_path("XDG_STATE_HOME", frame)
        if api.startswith("build_folders.") and last in BUILD_PATHS:
            return frozenset({Origin.PRIVATE if frame.isolation.private_build else Origin.BUILD})
        if last in {"process_start_time", "process_start", "pid_alive"} and node.args:
            return self.value(node.args[0], frame)
        if last in {"tool_folder", "inherited_temporary_parent"} and api.startswith("build_folders."):
            parent = keyword(node, "parent", 1)
            return self.value(parent, frame) if parent is not None else self.environment_path("TMPDIR", frame)
        if api == "Path.expanduser" or api == "path.expanduser":
            return self.environment_path("HOME", frame)
        if last in {"fixture_git_environment", "gate_isolation_environment", "private_ci_environment",
                    "config_environment"}:
            return frozenset({Origin.PRIVATE})
        if api == "build_folders.MainOutput":
            return frozenset({Origin.PRIVATE if frame.isolation.private_build else Origin.BUILD})
        if last in {"TemporaryDirectory", "NamedTemporaryFile", "mkdtemp", "mkstemp"}:
            return frozenset({Origin.PRIVATE})
        if (target in SPAWNS or target == "place.popen" or Origin.CHILD_FACTORY in frame.paths.get(dotted(node.func), ())
                or last in {"transient_scope", "start_verify", "start_memory_waiter", "start_supervised_verify",
                            "start_memory_queued_lint", "start_blocked"}):
            return frozenset({Origin.CHILD})
        if target == "subprocess.run":
            return frozenset({Origin.CHILD_RESULT})
        if target == "scripts.build_queue.program_start_test_support.FixtureChildPidPipe":
            return frozenset({Origin.CHILD_PID_PIPE})
        if last == "receive" and isinstance(node.func, ast.Attribute):
            if proves(self.value(node.func.value, frame), Origin.CHILD_PID_PIPE):
                return frozenset({Origin.PID})
        if target == "multiprocessing.get_context" and node.args and string(node.args[0]) == "fork":
            return frozenset({Origin.FORK_CONTEXT})
        if last == "Process" and isinstance(node.func, ast.Attribute):
            if proves(self.value(node.func.value, frame), Origin.FORK_CONTEXT):
                return frozenset({Origin.UNSTARTED_CHILD})
        if target == "scripts.lib.fork_test_support.ForkChildren":
            return frozenset({Origin.FORK_FIXTURE})
        if last == "start" and isinstance(node.func, ast.Attribute):
            if proves(self.value(node.func.value, frame), Origin.FORK_FIXTURE):
                return frozenset({Origin.CHILD})
        fixture = self.source.classes.get(target)
        admission_fixture = "scripts.build_queue.admission_test_support.AdmissionFixture"
        if target in {admission_fixture, "scripts.build_queue.placement_test_support.PlacementFixture"} or (
                fixture is not None and any(self.source.target(base) == admission_fixture for base in fixture.bases)):
            root = keyword(node, "root", 0)
            if root is None or self.value(root, frame) == frozenset({Origin.PRIVATE}):
                return frozenset({Origin.ADMISSION_FIXTURE})
        if target == "os.fork":
            return frozenset({Origin.FORK_RESULT})
        if target == "os.getpid":
            return frozenset({Origin.SELF_PID})
        if target == "os.getpgid":
            return frozenset({Origin.GROUP_NUMBER})
        if last in {"private_slice_name", "private_scope_name"} and last in self.methods:
            function = self.methods[last]
            statement = function.body[-1]
            if isinstance(statement, ast.Return):
                text = ast.unparse(statement)
                if "os.getpid()" in text and "time.monotonic_ns()" in text and (".slice" in text or ".scope" in text):
                    return frozenset({Origin.UNIT})
        if (last == "QueuePlaceFixture" and last in self.source.classes
                and "private_scopes" in functions(self.source.classes[last].body)):
            return frozenset({Origin.QUEUE_FIXTURE})
        if last == "owned_unit" and isinstance(node.func, ast.Attribute):
            if self.value(node.func.value, frame) == frozenset({Origin.SCOPE_GUARD}):
                return frozenset({Origin.UNIT})
        if target == "scripts.build_queue.program_start_test_support.PrivateScopeGuard":
            return frozenset({Origin.SCOPE_GUARD})
        if target == "scripts.lib.process_group.open_descendant_pidfd":
            return frozenset({Origin.PIDFD})
        if target == "os.pidfd_open" and node.args and proves(self.value(node.args[0], frame), Origin.PID):
            return frozenset({Origin.PIDFD})
        if last in {"loads", "load"} and node.args and target.startswith("json."):
            return self.value(node.args[0], frame) & {Origin.PROCESS_REPORT}
        if isinstance(node.func, ast.Attribute) and last in {"readline", "read", "decode", "strip", "split", "splitlines"}:
            return self.value(node.func.value, frame) & {Origin.PROCESS_REPORT}
        if target == "int" and node.args and proves(self.value(node.args[0], frame), Origin.PROCESS_REPORT):
            return frozenset({Origin.PID})
        if (target == "map" and len(node.args) == 2 and dotted(node.args[0]) == "int"
                and proves(self.value(node.args[1], frame), Origin.PROCESS_REPORT)):
            return frozenset({Origin.PID})
        if target in {"int", "str", "Path", "pathlib.Path", "os.fspath",
                      "os.path.abspath", "os.path.realpath", "os.path.join"}:
            return frozenset[Origin]().union(*(self.value(arg, frame) for arg in node.args))
        if self.context_entry(dotted(node.func), frame) or last in {"cast", "ExplicitBuildParent", "LinkedEditableRepository",
                    "RemoteEditableRepository", "UniqueBuildFolder", "StableOwnerFolder", "BuildFolderSpec"}:
            return frozenset[Origin]().union(*(self.value(arg, frame) for arg in (*node.args, *(item.value for item in node.keywords))))
        if isinstance(node.func, ast.Attribute) and last == "joinpath":
            origins = self.value(node.func.value, frame)
            for part in node.args:
                origins = joined_path_origins(origins, string(part))
            return origins
        if isinstance(node.func, ast.Attribute) and last in {"resolve", "absolute", "expanduser",
                                                           "with_name", "with_suffix", "with_stem", "expand"}:
            return self.value(node.func.value, frame)
        return frozenset()

    def has_private_parent(self, node: ast.expr, frame: Frame, seen: frozenset[str] = NO_BINDINGS,
                           *, known_private: bool = False) -> bool:
        if isinstance(node, SavedPath):
            return node.private_parent
        name = dotted(node)
        if name in frame.bindings and name not in seen:
            saved_private = known_private or proves(frame.paths.get(name, frozenset()), Origin.PRIVATE)
            return self.has_private_parent(frame.bindings[name], frame, seen | {name}, known_private=saved_private)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            suffix = string(node.right)
            return (bool(suffix) and not suffix.startswith("/") and ".." not in suffix.split("/")
                    and posixpath.normpath(suffix) != "."
                    and (known_private or proves(self.value(node.left, frame), Origin.PRIVATE)))
        if isinstance(node, ast.Call):
            if self.source.target(node.func) in {"Path", "pathlib.Path", "str"} and len(node.args) == 1:
                return self.has_private_parent(node.args[0], frame, seen, known_private=known_private)
            if isinstance(node.func, ast.Attribute) and node.func.attr in {"resolve", "absolute"}:
                return self.has_private_parent(node.func.value, frame, seen, known_private=known_private)
        return False

    def environment_path(self, key: str, frame: Frame) -> Origins:
        if key in ENV_PATHS:
            return frozenset({Origin.PRIVATE if FIXTURE_ENV[key] in frame.isolation.covered else ENV_PATHS[key]})
        return frozenset()

    def environment_mapping(self, node: ast.expr) -> ast.expr:
        if isinstance(node, ast.Call):
            name = dotted(node.func).removeprefix("self.")
            function = self.methods.get(name)
            if (function is not None and not node.args and not node.keywords
                    and isinstance(last := function.body[-1], ast.Return) and isinstance(last.value, ast.Dict)):
                statements = walk_nodes(function)
                returns = [item.value for item in statements if isinstance(item, ast.Return)]
                if len(returns) == 1 and isinstance(mapping := returns[0], ast.Dict):
                    local_names = {item.id for item in statements
                                   if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store)}
                    local_names.update(item.arg for item in statements if isinstance(item, ast.arg) and item.arg != "self")
                    values = [
                        value if not any(isinstance(part, ast.Name) and part.id in local_names for part in walk_nodes(value))
                        else ast.Constant(None)
                        for value in mapping.values
                    ]
                    return ast.Dict(keys=mapping.keys, values=values)
        return node

    def save_binding(self, node: ast.expr, frame: Frame) -> ast.expr:
        if (bound := frame.bindings.get(dotted(node))) is not None:
            return bound
        mapping = self.environment_mapping(node)
        if isinstance(mapping, ast.Dict):
            values: list[ast.expr] = []
            for key, value in zip(mapping.keys, mapping.values):
                if key is None:
                    value = self.save_binding(value, frame)
                elif string(key) in ENVIRONMENT_PATH_NAMES and not isinstance(value, SavedPath):
                    value = SavedPath(self.value(value, frame), self.path_token(value, frame))
                values.append(value)
            return ast.Dict(keys=mapping.keys, values=values)
        if (isinstance(node, ast.Call) and node.args
                and self.source.target(node.func) == "scripts.lint.memory_test_support.config_environment"
                and not isinstance(node.args[0], SavedPath)):
            directory = node.args[0]
            saved = SavedPath(self.value(directory, frame), self.path_token(directory, frame))
            return ast.Call(func=node.func, args=[saved, *node.args[1:]], keywords=node.keywords)
        return node

    def environment_value(self, node: ast.expr, name: str) -> ast.expr | None:
        if isinstance(node, ast.Dict):
            for key, value in reversed(tuple(zip(node.keys, node.values))):
                if key is None:
                    if (resolved := self.environment_value(value, name)) is not None:
                        return resolved
                elif string(key) == name:
                    return value
        if (isinstance(node, ast.Call) and node.args and name == "CONF_DIR"
                and self.source.target(node.func) == "scripts.lint.memory_test_support.config_environment"):
            return node.args[0]
        return None

    def path_token(self, node: ast.expr, frame: Frame, seen: frozenset[str] = NO_BINDINGS) -> str:
        if isinstance(node, SavedPath):
            return node.token
        name = dotted(node)
        if name in frame.bindings and name not in seen:
            return self.path_token(frame.bindings[name], frame, seen | {name})
        if isinstance(node, ast.Subscript):
            bound = frame.bindings.get(dotted(node.value))
            if bound is not None and (value := self.environment_value(
                    self.environment_mapping(bound), string(node.slice))) is not None:
                return self.path_token(value, frame, seen)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and string(node.right):
            return posixpath.join(self.path_token(node.left, frame, seen), string(node.right))
        if isinstance(node, ast.Call):
            if self.source.target(node.func) in {"Path", "pathlib.Path", "str"} and len(node.args) == 1:
                return self.path_token(node.args[0], frame, seen)
            if isinstance(node.func, ast.Attribute) and node.func.attr in {"resolve", "absolute"}:
                return self.path_token(node.func.value, frame, seen)
        if isinstance(node, ast.Attribute) and node.attr == "parent":
            return posixpath.dirname(self.path_token(node.value, frame, seen))
        return string(node) or ast.unparse(node)

    def install_build_configuration(self, directory: ast.expr, frame: Frame, *, private_by_default: bool) -> None:
        token = self.path_token(directory, frame)
        frame.isolation.build_config_directory = token
        private_directory = proves(self.value(directory, frame), Origin.PRIVATE)
        if private_by_default and private_directory:
            _ = frame.build_configurations.setdefault(token, True)
        frame.isolation.private_build = private_directory and frame.build_configurations.get(token, False)

    def record_build_configuration(self, path: ast.expr, frame: Frame, *, private: bool) -> None:
        token = self.path_token(path, frame)
        if posixpath.basename(token) != "build_folders.conf":
            return
        directory = posixpath.dirname(token)
        frame.build_configurations[directory] = private
        if directory == frame.isolation.build_config_directory:
            frame.isolation.private_build = private

    def private_build_configuration(self, content: ast.expr, frame: Frame) -> bool:
        source = self.configuration_text(content, frame)
        roots = [(match[1], match[2].strip()) for match in re.finditer(
            r"^[ \t]*(roots\.build(?:\.[^=\s]+)?)\s*=([^\r\n]*)", source, re.I | re.M
        )]
        private_prefixes = {"/<temporary>", "/<temporary>/"}
        if Access.HOME in frame.isolation.covered:
            private_prefixes.add("~/")
        return (any(key.lower() == "roots.build" for key, _ in roots) and all(
            ".." not in value.split("/") and "<unknown>" not in value
            and any(value == prefix or value.startswith(prefix.rstrip("/") + "/")
                    for prefix in private_prefixes)
            for _, value in roots
        ))

    def configuration_text(self, content: ast.expr, frame: Frame) -> str:
        if isinstance(content, ast.Constant) and isinstance(content.value, bytes):
            return content.value.decode(errors="replace")
        if isinstance(content, ast.JoinedStr):
            return "".join(self.configuration_text(part, frame) for part in content.values)
        if isinstance(content, ast.BinOp) and isinstance(content.op, ast.Add):
            return self.configuration_text(content.left, frame) + self.configuration_text(content.right, frame)
        if isinstance(content, ast.FormattedValue):
            if (proves(self.value(content.value, frame), Origin.PRIVATE)
                    and ".." not in self.path_token(content.value, frame).split("/")):
                return "/<temporary>"
            bound = frame.bindings.get(dotted(content.value), content.value)
            return string(bound) or "<unknown>"
        return string(content) or "<unknown>"

    def repository_configuration(self, path: ast.expr, frame: Frame) -> bool:
        source = self.path_token(path, frame)
        depth = len(Path(self.source.path).parents) - 1
        return source == f"Path(__file__).resolve().parents[{depth}]/config"

    def environment_override(self, name: str, value: ast.expr, frame: Frame) -> None:
        access = FIXTURE_ENV.get(name)
        state_root = name in STATE_ROOT_ENV.values()
        target_state = name in TARGET_STATE_VARIABLES
        if access is None and not state_root and not target_state:
            return
        if name == "CONF_DIR":
            self.install_build_configuration(value, frame, private_by_default=False)
        private = (proves(self.value(value, frame), Origin.PRIVATE)
                   and ".." not in self.path_token(value, frame).split("/"))
        if access is not None:
            if private or (name == "CONF_DIR" and self.repository_configuration(value, frame)):
                frame.isolation.covered.add(access)
            else:
                frame.isolation.covered.discard(access)
        binding = f"environment.{name}"
        if state_root:
            frame.isolation.patched[binding] = frozenset({Origin.PRIVATE if private else Origin.STATE})
        if target_state:
            if private:
                frame.isolation.patched[binding] = frozenset({Origin.PRIVATE})
            else:
                _ = frame.isolation.patched.pop(binding, None)

    def environment_fixture(self, node: ast.AST, frame: Frame, seen: frozenset[str] = NO_BINDINGS) -> None:
        key_name = dotted(node)
        if key_name in frame.bindings and key_name not in seen:
            directory = f"{key_name}['CONF_DIR']"
            if directory in frame.build_configurations:
                frame.isolation.build_config_directory = directory
                frame.isolation.private_build = frame.build_configurations[directory]
            self.environment_fixture(frame.bindings[key_name], frame, seen | {key_name})
        elif isinstance(node, ast.Attribute) and node.attr == "environment":
            self.environment_fixture(node.value, frame, seen)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            self.environment_fixture(node.left, frame, seen)
            self.environment_fixture(node.right, frame, seen)
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if key is None:
                    self.environment_fixture(value, frame, seen)
                else:
                    self.environment_override(string(key), value, frame)
        elif isinstance(node, ast.Call):
            mapped = self.environment_mapping(node)
            helper_name = dotted(node.func)
            if mapped is not node and helper_name not in seen:
                self.environment_fixture(mapped, frame, seen | {helper_name})
                return
            helper = helper_name.rpartition(".")[2]
            if helper in CONFIG_FIXTURES:
                frame.isolation.covered.add(Access.CONFIG)
            if helper in {"gate_isolation_environment", "queue_fixture", "fixture_git_environment"}:
                if helper != "fixture_git_environment":
                    frame.isolation.covered.add(Access.STAFF)
                frame.isolation.covered.add(Access.CONFIG)
            if node.args and self.source.target(node.func) == "scripts.lint.memory_test_support.config_environment":
                self.install_build_configuration(node.args[0], frame, private_by_default=True)
            elif helper in BUILD_ENVIRONMENTS and node.args:
                directory = ast.BinOp(left=node.args[0], op=ast.Div(), right=ast.Constant("config"))
                self.install_build_configuration(directory, frame, private_by_default=True)

    def activate_fixture_case(self, expression: ast.expr, frame: Frame, *, assigned_to: str = "") -> None:
        candidate = frame.bindings.get(dotted(expression), expression)
        constructor = self.methods.get("__init__")
        if candidate is expression and not isinstance(candidate, ast.Call) and constructor is not None:
            for statement in constructor.body:
                if (isinstance(statement, ast.AnnAssign) and dotted(statement.target) == dotted(expression)
                        and statement.value is not None):
                    candidate = statement.value
        if isinstance(candidate, ast.Call):
            name = self.source.target(candidate.func)
            receiver = assigned_to or dotted(expression)
            case_fixture(name, frame, receiver)
            if name == "scripts.review_links.test_review_submissions.ReviewSubmissionTests":
                frame.isolation.covered.update({Access.CONFIG, Access.STAFF, Access.STATE})
                home = SavedPath(frozenset({Origin.PRIVATE}), f"{receiver}.root")
                self.environment_override("HOME", home, frame)
                if receiver:
                    frame.paths[f"{receiver}.root"] = frozenset({Origin.PRIVATE})
            if name == "scripts.build_targets.test_ssh_eligibility.SshEligibilityTests":
                frame.isolation.covered.update({Access.CONFIG, Access.HOME})
                frame.isolation.private_build = True
                for variable in TARGET_STATE_VARIABLES:
                    frame.isolation.patched[f"environment.{variable}"] = frozenset({Origin.PRIVATE})

    def context_entry(self, target: str, frame: Frame) -> bool:
        if target.rpartition(".")[2] in BINDING_CONTEXTS:
            return True
        bound = frame.bindings.get(target)
        if isinstance(bound, ast.IfExp):
            return all(dotted(arm).rpartition(".")[2] in BINDING_CONTEXTS for arm in (bound.body, bound.orelse))
        return bound is not None and dotted(bound).rpartition(".")[2] in BINDING_CONTEXTS

    def activate(self, node: ast.AST, frame: Frame) -> None:
        if not isinstance(node, ast.Call):
            return
        target = self.source.target(node.func)
        last = target.rpartition(".")[2]
        if self.context_entry(dotted(node.func), frame):
            for argument in node.args:
                self.activate(argument, frame)
        if target == "typing.cast" and len(node.args) == 2:
            self.activate(node.args[1], frame)
        if last in {"set_up_fixture", "setUp", "set_up_review"}:
            for argument in node.args:
                self.activate_fixture_case(argument, frame)
            if isinstance(node.func, ast.Attribute):
                self.activate_fixture_case(node.func.value, frame)
        if last in STAFF_FIXTURES:
            frame.isolation.covered.add(Access.STAFF)
        if target == "scripts.accounts.home_test_support.scratch_accounts_config":
            frame.isolation.covered.add(Access.CONFIG)
        if last == "scratch_account_home" or target == "scripts.accounts.move_test_support.world_home":
            frame.isolation.covered.update({Access.HOME, Access.CONFIG, Access.STATE, Access.STAFF})
        if last in {"director_wait_fixture", "isolated_staff_snapshot"}:
            frame.isolation.covered.add(Access.STAFF)
        if last in {"watch_fixture", "AdmissionFixture", "PlacementFixture", "placement_test_environment",
                    "moment_fixture", "mac_backoff_fixture"}:
            frame.isolation.covered.add(Access.CONFIG)
        if last in BUILD_CONTEXTS:
            frame.isolation.private_build = True
        if (target == "scripts.copies.remote_test_support.local_remote_transport" and node.args
                and self.value(node.args[0], frame) == frozenset({Origin.PRIVATE})):
            frame.isolation.patched["environment.MAC_TEST_STATE_DIR"] = frozenset({Origin.PRIVATE})
            frame.isolation.covered.update({Access.CONFIG, Access.HOME})
            frame.isolation.private_build = True
        if last == "isolate_state_home":
            frame.isolation.covered.add(Access.STATE)
        if target in {"patch.dict", "mock.patch.dict", "unittest.mock.patch.dict"} and node.args:
            if dotted(node.args[0]) == "os.environ" or string(node.args[0]) == "os.environ":
                clear = keyword(node, "clear", 2)
                if isinstance(clear, ast.Constant) and clear.value is True:
                    frame.isolation.cleared_environment = True
                if len(node.args) > 1:
                    self.environment_fixture(node.args[1], frame)
                for item in node.keywords:
                    if item.arg and item.arg not in {"clear", "in_dict", "values"}:
                        self.environment_override(item.arg, item.value, frame)
        if (target in {"patch", "mock.patch", "unittest.mock.patch", "patch.object", "mock.patch.object",
                       "unittest.mock.patch.object"}
                and not any(arg.arg == "wraps" for arg in node.keywords)):
            if target.endswith("patch.object") and len(node.args) >= 2:
                patched = f"{self.source.target(node.args[0])}.{string(node.args[1])}"
            elif node.args:
                patched = string(node.args[0])
            else:
                return
            position = 2 if target.endswith("patch.object") else 1
            value = next((arg.value for arg in node.keywords if arg.arg in {"return_value", "new"}),
                         node.args[position] if len(node.args) > position else None)
            api = short_api(patched)
            origins: Origins = self.value(value, frame) if value is not None else frozenset()
            if api == "tempfile.tempdir":
                frame.isolation.temp_directory_cache_reset = isinstance(value, ast.Constant) and value.value is None
            if api == "tempfile._candidate_tempdir_list" and not (
                    isinstance(value, (ast.List, ast.Tuple)) and value.elts
                    and all(proves(self.value(item, frame), Origin.PRIVATE) for item in value.elts)):
                origins = frozenset()
            frame.isolation.patched[api] = origins

    def report(self, line: int, access: Access) -> None:
        self.found.add((line, access))

    def paths(self, roots: Origins, line: int, *, write: bool) -> None:
        if write and Origin.CGROUP in roots:
            self.report(line, Access.CGROUP_WRITE)
        if write and Origin.BUILD in roots:
            self.report(line, Access.BUILD_WRITE)
        if write:
            return
        for origin, access in ((Origin.HOME, Access.HOME), (Origin.BUILD, Access.HOME), (Origin.CONFIG, Access.CONFIG),
                               (Origin.STATE, Access.STATE), (Origin.STAFF, Access.STAFF),
                               (Origin.TEMPORARY, Access.TEMPORARY), (Origin.PROC, Access.PROCESS)):
            if origin in roots and Origin.PID not in roots:
                self.report(line, access)

    def effects(self, call: ast.Call, frame: Frame) -> None:
        target = self.source.target(call.func)
        api = short_api(target)
        last = target.rpartition(".")[2]
        if api in frame.isolation.patched:
            return
        args = call.args
        if target == "scripts.lint.memory_test_support.config_environment" and args:
            directory = self.path_token(args[0], frame)
            private = proves(self.value(args[0], frame), Origin.PRIVATE)
            frame.build_configurations[directory] = private
            if directory == frame.isolation.build_config_directory:
                frame.isolation.private_build = private
        if api in STAFF_CALLS and Access.STAFF not in frame.isolation.covered:
            snapshot = api if api.startswith("staff.") else "staff.local_snapshot"
            if snapshot not in frame.isolation.patched:
                self.report(call.lineno, Access.STAFF)
        if api.startswith("conf.") and last in CONFIG_READS and not any(arg.arg == "load" for arg in call.keywords):
            operand = keyword(call, "file", 0)
            path_origins = self.value(operand, frame) if operand is not None else frozenset[Origin]()
            if path_origins & {Origin.CONFIG, Origin.HOME, Origin.BUILD, Origin.STATE} or (
                    Access.CONFIG not in frame.isolation.covered and (operand is None or string(operand))
                    and Origin.PRIVATE not in path_origins):
                self.report(call.lineno, Access.CONFIG)
        if last == "signal_descendant" and target != "scripts.lib.process_group.signal_descendant":
            self.report(call.lineno, Access.SIGNAL)
        signal_api, signal_call = api, call
        deferred = last in {"addCleanup", "callback"} and bool(args)
        if deferred:
            signal_api = short_api(self.source.target(args[0]))
            helper = dotted(args[0]).removeprefix("self.").removeprefix("cls.")
            callback = self.methods.get(helper)
            if callback is not None and any(
                    self.value(argument, frame) & {Origin.GROUP_NUMBER, Origin.PID} for argument in args[1:]):
                raw_signals = (SIGNAL_CALLS - {"signal.pidfd_send_signal"}) | {"process_group.send_process_group"}
                if any(short_api(self.source.target(item.func)) in raw_signals
                       for statement in callback.body for item in self.source.calls_in(statement)):
                    _ = self.invoke(helper, frame.copy(), tuple(args[1:]), deferred=True)
            signal_call = ast.Call(func=args[0], args=args[1:], keywords=call.keywords)
        signal_name = signal_api.rpartition(".")[2]
        if signal_api in SIGNAL_CALLS or signal_name == "send_process_group":
            if signal_name == "send_process_group" and "os.killpg" in frame.isolation.patched:
                return
            signal_number = keyword(signal_call, "sig" if signal_name == "pidfd_send_signal" else "signum", 1)
            operand_name = {"pidfd_send_signal": "pidfd", "killpg": "pgid"}.get(signal_name, "pid")
            operand = keyword(signal_call, operand_name, 0)
            if operand is not None and not (isinstance(signal_number, ast.Constant) and signal_number.value == 0):
                expected = Origin.PIDFD if signal_name == "pidfd_send_signal" else Origin.PID
                actual = self.value(operand, frame)
                self_signal = signal_api == "os.kill" and proves(actual, Origin.SELF_PID)
                if not self_signal and not proves(actual, expected):
                    self.report(call.lineno, Access.SIGNAL)
        if target == "os.getppid":
            self.report(call.lineno, Access.PROCESS)
        command_args = keyword(call, "args", 0) if target in SUBPROCESS_CALLS else None
        if (last in {"addCleanup", "callback"} and len(args) > 1
                and self.source.target(args[0]) in SUBPROCESS_CALLS):
            command_args = args[1]
        if command_args is not None:
            argv = frame.bindings.get(dotted(command_args), command_args)
            if isinstance(argv, (ast.List, ast.Tuple)) and argv.elts:
                self.command(self.command_words(argv.elts, frame), call, frame)
            elif any(item.arg == "shell" and isinstance(item.value, ast.Constant)
                     and item.value.value is True for item in call.keywords):
                for finding in shell_findings(self.source.path, string(argv), line_offset=argv.lineno - 1):
                    self.report(finding.line, finding.access)
        if last in {"connect", "connect_ex"} and args:
            roots = self.value(args[0], frame)
            path = string(args[0])
            if (roots.intersection({Origin.HOME, Origin.STATE, Origin.TEMPORARY})
                    or path.startswith("/") and path.endswith(".sock")):
                self.report(call.lineno, Access.SERVICE)
        if api in {"mac_test.command_claim", "mac_test.command_release"}:
            state = keyword(call, "paths", 1)
            if state is not None and Origin.TARGET_STATE in self.value(state, frame):
                self.report(call.lineno, Access.TARGET_CLAIM)
        if api == "mac_linux.unowned" and (folder := keyword(call, "folder", 0)) is not None:
            self.paths(self.value(folder, frame), call.lineno, write=False)
        if last == "open":
            module_call = target in {"open", "io.open", "os.open"}
            if module_call:
                path = keyword(call, "path" if target == "os.open" else "file", 0)
            else:
                path = call.func.value if isinstance(call.func, ast.Attribute) else None
            mode = keyword(call, "flags", 1) if target == "os.open" else keyword(call, "mode", int(module_call))
            write = bool(mode and (re.search(r"O_(?:CREAT|WRONLY|RDWR|TRUNC|APPEND)", ast.unparse(mode))
                         if target == "os.open" else set(string(mode)) & set("wax+")))
            if path is not None:
                self.paths(self.value(path, frame), call.lineno, write=write)
        if last in PATH_WRITES | PATH_READS:
            if target.startswith(("os.", "shutil.")):
                if target.startswith("shutil.") and last in {"copy", "copy2", "copytree", "copyfile"}:
                    if (source := keyword(call, "src", 0)) is not None:
                        self.paths(self.value(source, frame), call.lineno, write=False)
                    operands = [keyword(call, "dst", 1)]
                elif last in {"rename", "replace", "symlink", "link", "move"}:
                    operands = [keyword(call, "src", 0), keyword(call, "dst", 1)]
                else:
                    operands = [keyword(call, "name" if last in {"makedirs", "removedirs"} else "path", 0)]
            else:
                operands = [call.func.value] if isinstance(call.func, ast.Attribute) else []
                if last in {"rename", "replace", "hardlink_to"}:
                    operands.extend(args[:1])
            for operand in operands:
                if operand is not None:
                    if last == "is_dir" and self.path_token(operand, frame) == "/proc":
                        continue
                    self.paths(self.value(operand, frame), call.lineno, write=last in PATH_WRITES)
        if api.startswith("build_folders."):
            if last in {"remove_build_folder", "build_folder_claim_lock", "unit_allocation_lock",
                        "build_folder_creation", "sweep_temporary_build_folders", "release_removed_folder"}:
                for argument in args:
                    self.paths(self.value(argument, frame), call.lineno, write=True)
            if last == "create_build_folder" and args:
                request = self.value(args[0], frame)
                if Origin.BUILD in request:
                    self.report(call.lineno, Access.BUILD_WRITE)
            if last == "inherited_temporary_parent" and Access.TEMPORARY not in frame.isolation.covered:
                self.report(call.lineno, Access.TEMPORARY)
        if last == "guarded_write" and args and isinstance(call.func, ast.Attribute):
            if (Origin.SCOPE_GUARD not in self.value(call.func.value, frame)
                    or "builds.slice" in self.path_token(args[0], frame).split("/")):
                self.paths(self.value(args[0], frame), call.lineno, write=True)
        if api == "process_stop.stop_slice":
            root = frame.isolation.patched.get("process_stop.CGROUP_ROOT", frozenset({Origin.CGROUP}))
            self.paths(root, call.lineno, write=True)
        if last == "stop_scope" and args:
            self.paths(self.value(args[0], frame), call.lineno, write=True)
        if api == "tempfile.gettempdir" and Access.TEMPORARY not in frame.isolation.covered:
            candidates = frame.isolation.patched.get("tempfile._candidate_tempdir_list", frozenset())
            if not proves(candidates, Origin.PRIVATE) or not frame.isolation.temp_directory_cache_reset:
                self.report(call.lineno, Access.TEMPORARY)
        if last == "write_private_build_roots" and len(args) >= 2:
            self.record_build_configuration(args[0], frame, private=proves(self.value(args[1], frame), Origin.PRIVATE))
        if last == "write_config_fixture" and args and len(args) > 1:
            if re.search(r"^\s*roots\.build(?:\.|\s*=)", self.configuration_text(args[1], frame), re.I | re.M):
                private = self.private_build_configuration(args[1], frame)
                self.record_build_configuration(args[0], frame, private=private)
        if last in {"write_text", "write_bytes"} and args and isinstance(call.func, ast.Attribute):
            private = self.private_build_configuration(args[0], frame)
            self.record_build_configuration(call.func.value, frame, private=private)
        if api == "build_folder_lock.hold_named_lock" and args:
            self.paths(frozenset[Origin]().union(*(self.value(arg, frame) for arg in args[:2])),
                       call.lineno, write=True)
        if last in {"write_text_atomic", "atomic_sample", "write_config_fixture"} and args:
            self.paths(self.value(args[0], frame), call.lineno, write=True)

    def command_words(self, words: list[ast.expr], frame: Frame) -> list[ast.expr]:
        result: list[ast.expr] = []
        for word in words:
            if isinstance(word, ast.Starred):
                contents = frame.bindings.get(dotted(word.value), word.value)
                if isinstance(contents, (ast.List, ast.Tuple)):
                    result.extend(contents.elts)
                    continue
            result.append(word)
        return result

    def private_scope_launch(self, words: list[ast.expr], frame: Frame) -> bool:
        options: set[str] = set()
        private_options: set[str] = set()
        for word in words:
            option = string(word)
            if option == "--":
                break
            if isinstance(word, ast.JoinedStr) and word.values:
                option = string(word.values[0])
                if len(word.values) == 2 and proves(self.value(word.values[1], frame), Origin.UNIT):
                    private_options.add(option)
                elif option.startswith(("--unit", "--slice")):
                    return False
            elif not option:
                return False
            options.add(option)
        unit_options = {option for option in options if option.startswith(("--unit", "--slice"))}
        return "--scope" in options and bool(unit_options) and unit_options <= private_options

    def command(self, words: list[ast.expr], call: ast.Call, frame: Frame) -> None:
        if not words:
            return
        command = Path(string(words[0])).name
        if command in SERVICES and command not in frame.isolation.patched:
            options = tuple(string(word) for word in words[1:3])
            manager_targets = words[3:]
            private_stop = (command == "systemctl" and options in {
                ("--user", "stop"), ("--user", "reset-failed"),
            } and bool(manager_targets)
                and all(not isinstance(word, ast.Starred) and proves(self.value(word, frame), Origin.UNIT)
                        for word in manager_targets))
            private_launch = command == "systemd-run" and self.private_scope_launch(words[1:], frame)
            if not private_stop and not private_launch:
                self.report(call.lineno, Access.SERVICE)
        if command == "ps":
            roots = frozenset[Origin]().union(*(self.value(arg, frame) for arg in words[1:]))
            if Origin.PID not in roots:
                self.report(call.lineno, Access.PROCESS)
        if command in PATH_WRITES | {"rm", "mv", "cp", "install", "tee"}:
            for argument in words[1:]:
                self.paths(self.value(argument, frame), call.lineno, write=True)
        if command == "kill":
            for index in signal_operands(tuple(string(word) for word in words[1:])):
                if not proves(self.value(words[index + 1], frame), Origin.PID):
                    self.report(call.lineno, Access.SIGNAL)
        if command in {"bash", "sh", "zsh"} and len(words) > 2 and string(words[1]) == "-c":
            for finding in shell_findings(self.source.path, string(words[2]), line_offset=words[2].lineno - 1):
                self.report(finding.line, finding.access)
        cwd = keyword(call, "cwd", len(call.args))
        if cwd is not None:
            self.paths(self.value(cwd, frame), call.lineno, write=False)

    def expression(self, node: ast.AST, frame: Frame) -> Origins:
        for call in self.source.calls_in(node):
            self.effects(call, frame)
            name = dotted(call.func)
            if name.rpartition(".")[2] in {"patch", "object"}:
                for argument in call.keywords:
                    callback = frame.local_functions.get(dotted(argument.value))
                    if argument.arg == "side_effect" and callback and any(
                            self.source.target(item.func).endswith((".command_claim", ".command_release"))
                            for statement in callback.body for item in self.source.calls_in(statement)):
                        _ = self.block(callback.body, frame.copy())
            local = name.removeprefix("self.").removeprefix("cls.")
            if local in self.methods:
                returned = self.invoke(local, frame, tuple(call.args))
                if returned and local not in {"private_slice_name", "private_scope_name"}:
                    frame.values[call] = returned
            if isinstance(call.func, ast.Attribute) and call.func.attr == "setUp" and (
                    isinstance(call.func.value, ast.Call) and dotted(call.func.value.func) == "super"):
                self.set_up(frame)
            if self.context_entry(name, frame) or name.rpartition(".")[2] in {
                "set_up_fixture", "setUp", "moment_fixture", "set_up_review",
            }:
                self.activate(call, frame)
            if isinstance(call.func, ast.Attribute) and call.func.attr == "update":
                binding = dotted(call.func.value)
                if binding == "os.environ":
                    for argument in call.args:
                        self.environment_fixture(argument, frame)
                    for item in call.keywords:
                        if item.arg:
                            self.environment_override(item.arg, item.value, frame)
                        else:
                            self.environment_fixture(item.value, frame)
                if binding in frame.bindings:
                    keys: list[ast.expr | None] = [None] * (1 + len(call.args))
                    keys.extend(ast.Constant(item.arg) if item.arg else None for item in call.keywords)
                    values = [frame.bindings[binding], *call.args, *(item.value for item in call.keywords)]
                    frame.bindings[binding] = self.save_binding(ast.Dict(keys=keys, values=values), frame)
            if isinstance(call.func, ast.Attribute):
                receiver = dotted(call.func.value)
                if call.func.attr == "wait" and proves(self.value(call.func.value, frame), Origin.CHILD):
                    child = frame.bindings.get(receiver)
                    for name in frame.paths:
                        binding = frame.bindings.get(name)
                        saved_pid = (isinstance(binding, ast.Attribute) and binding.attr == "pid"
                                     and dotted(binding.value) == receiver)
                        if name == receiver or saved_pid or (child is not None and binding is child):
                            frame.paths[name] = frozenset({Origin.UNOWNED_PID})
                if call.func.attr == "start" and proves(self.value(call.func.value, frame), Origin.UNSTARTED_CHILD):
                    frame.paths[receiver] = frozenset({Origin.CHILD})
                empty_list = frame.bindings.get(receiver)
                if (call.func.attr == "append" and call.args and isinstance(empty_list, ast.List)
                        and not empty_list.elts):
                    appended = self.value(call.args[0], frame)
                    prior = frame.paths.get(receiver, frozenset())
                    if appended in {frozenset({Origin.CHILD}), frozenset({Origin.PIDFD})} and not prior - appended:
                        frame.paths[receiver] = appended
                    else:
                        frame.paths[receiver] = frozenset({Origin.UNOWNED_PID})
            if self.source.target(call.func) == "os.close" and call.args:
                descriptor = dotted(call.args[0])
                if frame.paths.get(descriptor) == frozenset({Origin.PIDFD}):
                    identity = frame.bindings.get(descriptor)
                    for name, binding in frame.bindings.items():
                        if name == descriptor or binding is identity:
                            frame.paths[name] = frozenset()
            if self.source.target(call.func) == "os.waitpid" and call.args and len(call.args) > 1:
                pid = dotted(call.args[0])
                if (self.source.target(call.args[1]) == "os.WNOHANG"
                        and frame.paths.get(pid) == frozenset({Origin.POSITIVE_PID})):
                    frame.paths[pid] = frozenset({Origin.PID})
        return self.value(node, frame)

    @staticmethod
    def refine_fork(test: ast.expr, yes: Frame, no: Frame) -> None:
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            TestCaseScan.refine_fork(test.operand, no, yes)
            return
        name = dotted(test)
        parent, child = yes, no
        if (isinstance(test, ast.Compare) and len(test.ops) == 1
                and isinstance(test.comparators[0], ast.Constant) and test.comparators[0].value == 0):
            name = dotted(test.left)
            if isinstance(test.ops[0], (ast.Eq, ast.LtE)):
                parent, child = no, yes
            elif not isinstance(test.ops[0], (ast.NotEq, ast.Gt)):
                return
            if (name and isinstance(test.ops[0], (ast.Gt, ast.LtE)) and
                    not yes.paths.get(name, frozenset()) & {Origin.PID, Origin.FORK_RESULT}):
                parent.paths[name] = frozenset({Origin.POSITIVE_PID})
        if yes.paths.get(name) == frozenset({Origin.FORK_RESULT}):
            parent.paths[name] = frozenset({Origin.PID})
            child.paths[name] = frozenset()

    @staticmethod
    def refine_child_status(test: ast.expr, yes: Frame, no: Frame) -> None:
        if not (isinstance(test, ast.Compare) and len(test.ops) == 1
                and isinstance(test.ops[0], (ast.Is, ast.IsNot))
                and isinstance(test.comparators[0], ast.Constant) and test.comparators[0].value is None):
            return
        status = test.left
        if isinstance(status, ast.Call) and not status.args and not status.keywords:
            status = status.func
            field = "poll"
        else:
            field = "returncode"
        if not isinstance(status, ast.Attribute) or status.attr != field:
            return
        name = dotted(status.value)
        if yes.paths.get(name) != frozenset({Origin.CHILD, Origin.UNOWNED_PID}):
            return
        running, ended = (yes, no) if isinstance(test.ops[0], ast.Is) else (no, yes)
        running.paths[name] = frozenset({Origin.CHILD})
        ended.paths[name] = frozenset({Origin.UNOWNED_PID})

    @staticmethod
    def exits(body: list[ast.stmt]) -> bool:
        for statement in body:
            if isinstance(statement, (ast.Return, ast.Raise, ast.Continue, ast.Break)):
                return True
            if isinstance(statement, ast.Try) and TestCaseScan.exits(statement.finalbody):
                return True
            if (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)
                    and dotted(statement.value.func) in {"os._exit", "sys.exit"}):
                return True
        return False

    def bind_assignment(self, target: ast.expr, expression: ast.expr, frame: Frame) -> None:
        if isinstance(target, ast.Subscript) and string(target.slice) in ENVIRONMENT_PATH_NAMES:
            name = dotted(target.value)
            if (mapping := frame.bindings.get(name)) is not None and self.source.target(target.value) != "os.environ":
                updated = self.save_binding(ast.Dict(keys=[None, target.slice], values=[mapping, expression]), frame)
                frame.bindings.update({alias: updated for alias, bound in frame.bindings.items() if bound is mapping})
        if name := dotted(target):
            frame.bindings[name] = self.save_binding(expression, frame)
            if (isinstance(expression, ast.Call)
                    and self.source.target(expression.func) == "scripts.lib.fixture_test_support.set_up_fixture"
                    and len(expression.args) == 2):
                self.activate_fixture_case(expression.args[1], frame, assigned_to=name)

    def block(self, body: list[ast.stmt], frame: Frame) -> Origins:
        returns: set[Origin] = set()
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                frame.local_functions[node.name] = node
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                context = frame.copy()
                for item in node.items:
                    value = self.expression(item.context_expr, context)
                    self.activate(item.context_expr, context)
                    if item.optional_vars is not None:
                        context.assign(item.optional_vars, value)
                returns.update(self.block(node.body, context))
                frame.paths.update(context.paths)
                frame.bindings.update(context.bindings)
                frame.build_configurations.update(context.build_configurations)
            elif isinstance(node, (ast.If, ast.While)):
                _ = self.expression(node.test, frame)
                yes, no = frame.copy(), frame.copy()
                self.refine_fork(node.test, yes, no)
                self.refine_child_status(node.test, yes, no)
                returns.update(self.block(node.body, yes))
                returns.update(self.block(node.orelse, no))
                if isinstance(node, ast.If) and self.exits(node.body):
                    frame.paths.update(no.paths)
                    continuing = (no,)
                elif isinstance(node, ast.If) and self.exits(node.orelse):
                    frame.paths.update(yes.paths)
                    continuing = (yes,)
                else:
                    continuing = (yes, no)
                    empty: Origins = frozenset()
                    for name in yes.paths.keys() | no.paths.keys():
                        left = yes.paths.get(name, empty)
                        right = no.paths.get(name, empty)
                        # Both copies share the original immutable origins until a branch assigns a new value.
                        if left is right and left is frame.paths.get(name):
                            continue
                        if not left.isdisjoint(PROCESS_ORIGINS) or not right.isdisjoint(PROCESS_ORIGINS):
                            choices: tuple[Origins, ...] = (left, right)
                            binding = frame.bindings.get(name)
                            if isinstance(binding, ast.List) and not binding.elts:
                                choices = tuple(choice for choice in choices if choice)
                            frame.paths[name] = alternatives(choices)
                        elif Origin.PRIVATE in left or Origin.PRIVATE in right:
                            frame.paths[name] = left if left == right else (left | right) - {Origin.PRIVATE}
                if all(Access.CONFIG in branch.isolation.covered for branch in continuing):
                    frame.isolation.covered.add(Access.CONFIG)
                else:
                    frame.isolation.covered.discard(Access.CONFIG)
                frame.isolation.private_build = all(branch.isolation.private_build for branch in continuing)
                frame.isolation.temp_directory_cache_reset = all(
                    branch.isolation.temp_directory_cache_reset for branch in continuing)
                directories = {branch.isolation.build_config_directory for branch in continuing}
                frame.isolation.build_config_directory = directories.pop() if len(directories) == 1 else ""
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                inner = frame.copy()
                values = self.expression(node.iter, frame)
                if (isinstance(node.target, (ast.Tuple, ast.List)) and isinstance(node.iter, (ast.Tuple, ast.List))
                        and all(isinstance(row, (ast.Tuple, ast.List)) for row in node.iter.elts)):
                    rows = [row.elts for row in node.iter.elts if isinstance(row, (ast.Tuple, ast.List))]
                    for index, target in enumerate(node.target.elts):
                        if all(index < len(row) for row in rows):
                            inner.assign(target, alternatives(self.value(row[index], frame) for row in rows))
                else:
                    inner.assign(node.target, values)
                returns.update(self.block(node.body, inner))
                for name, value in frame.paths.items():
                    if name in inner.paths and inner.paths[name] != value:
                        collection = frame.bindings.get(name)
                        if not value and isinstance(collection, ast.List) and not collection.elts:
                            frame.paths[name] = inner.paths[name]
                        elif value & PROCESS_ORIGINS:
                            frame.paths[name] = alternatives((value, inner.paths[name]))
                returns.update(self.block(node.orelse, frame.copy()))
            elif isinstance(node, (ast.Try, ast.TryStar)):
                before = frame.copy()
                returns.update(self.block(node.body, frame))
                returns.update(self.block(node.orelse, frame))
                for handler in node.handlers:
                    handled = before.copy()
                    returns.update(self.block(handler.body, handled))
                    if not self.exits(handler.body):
                        for name, origin in before.paths.items():
                            if proves(origin, Origin.POSITIVE_PID) and proves(
                                    frame.paths.get(name, frozenset()), Origin.PID):
                                frame.paths[name] = alternatives((frame.paths[name], handled.paths[name]))
                if node.finalbody:
                    # A wait in the try block can raise before it reaps a child.
                    reaped = {name: alternatives((value, frame.paths[name]))
                              for name, value in before.paths.items()
                              if value & {Origin.CHILD, Origin.PID}
                              and proves(frame.paths.get(name, frozenset()), Origin.UNOWNED_PID)}
                    frame.paths.update(reaped)
                    returns.update(self.block(node.finalbody, frame))
                    for name, value in reaped.items():
                        if frame.paths[name] == value:
                            frame.paths[name] = frozenset({Origin.UNOWNED_PID})
            elif isinstance(node, ast.Match):
                _ = self.expression(node.subject, frame)
                for case in node.cases:
                    returns.update(self.block(case.body, frame.copy()))
            elif isinstance(node, ast.Assign):
                value = self.expression(node.value, frame)
                for target in node.targets:
                    frame.assign(target, value)
                    if isinstance(target, ast.Subscript) and self.source.target(target.value) == "os.environ":
                        self.environment_override(string(target.slice), node.value, frame)
                    self.bind_assignment(target, node.value, frame)
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                frame.assign(node.target, self.expression(node.value, frame))
                self.bind_assignment(node.target, node.value, frame)
            elif isinstance(node, ast.Return) and node.value is not None:
                returns.update(self.expression(node.value, frame))
            else:
                _ = self.expression(node, frame)
        return frozenset(returns)


SHELL_FUNCTION = re.compile(r"^(?:function\s+)?(test_\w+)\s*\(\)")
SHELL_BINDING = re.compile(r"^(?:export\s+)?([A-Za-z_]\w*)=(.+)$")
SHELL_VARIABLE = re.compile(r"\$\{?(\w+)\}?")
SHELL_REDIRECT = re.compile(r"(?:^|\s)(?:[0-9]*>>?|[0-9]*<>)(?!=)\s*(\S+)")


def signal_operands(words: tuple[str, ...]) -> range:
    if not words:
        return range(0)
    option = words[0]
    if option in {"-0", "-l", "-L"}:
        return range(0)
    start = 0
    if option in {"-s", "-n"} and len(words) >= 2:
        if words[1] == "0":
            return range(0)
        start = 2
    elif option.startswith("-"):
        start = 1
    if start < len(words) and words[start] == "--":
        start += 1
    return range(start, len(words))


def shell_findings(path: str, source: str, *, line_offset: int = 0) -> Iterator[Finding]:
    bindings: dict[str, str] = {}
    test = Path(path).stem
    for line, raw in enumerate(source.splitlines(), start=line_offset + 1):
        text = raw.strip()
        if not text or text.startswith("#"):
            continue
        if match := SHELL_FUNCTION.match(text):
            test = match[1]
        try:
            lexer = shlex.shlex(text, posix=True, punctuation_chars=";&|")
            lexer.whitespace_split = True
            words = tuple(lexer)
        except ValueError:
            continue
        if not words:
            continue
        segments: list[list[str]] = [[]]
        for word in words:
            if word in {";", "&", "&&", "|", "||"}:
                segments.append([])
            else:
                segments[-1].append(word)
        for segment in segments:
            if segment and segment[0] in {"then", "else", "do"}:
                segment = segment[1:]
            if not segment:
                continue
            if match := SHELL_BINDING.fullmatch(" ".join(segment)):
                bindings[match[1]] = match[2]
            command, *args = segment
            if (Path(command).name == "systemctl" and "stop" in args
                    and any(SHELL_VARIABLE.sub(lambda var: bindings.get(var[1], var[0]), word) == "builds.slice"
                            for word in args)):
                yield Finding(path, line, test, Access.SERVICE)
            targets = args if command in {"rm", "mkdir", "rmdir", "touch", "mv", "cp", "install", "tee"} else []
            for argument in targets:
                expanded = SHELL_VARIABLE.sub(lambda match: bindings.get(match[1], match[0]), argument.strip("'\""))
                roots = literal_origin(expanded)
                if Origin.BUILD in roots:
                    yield Finding(path, line, test, Access.BUILD_WRITE)
                if Origin.CGROUP in roots:
                    yield Finding(path, line, test, Access.CGROUP_WRITE)
            if command == "kill":
                for index in signal_operands(tuple(args)):
                    argument = args[index]
                    pid = SHELL_VARIABLE.sub(lambda match: bindings.get(match[1], match[0]), argument)
                    if pid not in {"$$", "$!"}:
                        yield Finding(path, line, test, Access.SIGNAL)
        for match in SHELL_REDIRECT.finditer(text):
            argument = SHELL_VARIABLE.sub(lambda var: bindings.get(var[1], var[0]), match[1].strip("'\""))
            roots = literal_origin(argument)
            if Origin.BUILD in roots:
                yield Finding(path, line, test, Access.BUILD_WRITE)
            if Origin.CGROUP in roots:
                yield Finding(path, line, test, Access.CGROUP_WRITE)


def scan_file(item: tuple[Path, Path]) -> tuple[Finding, ...]:
    repository, path = item
    source = path.read_text(encoding="utf-8")
    relative = path.relative_to(repository).as_posix()
    if path.suffix == ".sh":
        return tuple(shell_findings(relative, source))
    if CANDIDATE.search(source):
        return tuple(TestSource(relative, source).scan())
    return ()


def findings(repository: Path) -> Iterator[Finding]:
    scripts = repository / "scripts"
    paths = set(scripts.rglob("test_*.py")) | set(scripts.rglob("*_test.py")) | set(scripts.rglob("test_*.sh"))
    files = [(repository, path) for path in sorted(paths)]
    if len(files) <= 1:
        for item in files:
            yield from scan_file(item)
        return
    directories = {path.parent for path in paths}
    workers = min(os.process_cpu_count() or 1, len(directories))
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for found in pool.map(scan_file, files):
            yield from found


def violations(repository: Path) -> list[Finding]:
    # A kept place names its test and statement, not a line, so an edit that moves the line keeps it.
    # Each kept place covers one finding: a second site of the same statement in the test still fails.
    kept = Counter((place.path, place.test, place.access, place.statement) for place in KEPT_PLACES)
    found: list[Finding] = []
    for finding in sorted(set(findings(repository)),
                          key=lambda finding: (finding.path, finding.line, finding.test, finding.access.name,
                                               finding.statement)):
        key = (finding.path, finding.test, finding.access, finding.statement)
        if kept[key]:
            kept[key] -= 1
        else:
            found.append(finding)
    return found


class Arguments(argparse.Namespace):
    tree: Path = Path(__file__).resolve().parents[2]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("tree", type=Path, nargs="?", default=Arguments.tree)
    arguments = Arguments()
    _ = parser.parse_args(namespace=arguments)
    found = violations(arguments.tree)
    for finding in found:
        print(finding.message())
    if not found:
        print("Live state check passed.")
    return int(bool(found))


if __name__ == "__main__":
    raise SystemExit(main())
