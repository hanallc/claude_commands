"""L643. Compare two checkouts on one AWS box. Read the gate log with this script."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import resource
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple, cast

OLD = "55df4db1fcae00246f3a74552a13a0ff0a113ac2"
NEW = "c1b78c8bae6ad828220825942dacc12634312767"
JOBS = 16
MODULES = """
production/test_merge_checkpoint_bump.py
direct/test_verify_doc_checkout.py
direct/test_verify_tree_cancel_lint.py
shot_report/test_transcripts.py
direct/test_verify_lint_repair_grant.py
style/test_style_proposals.py
copies/test_copy_guard.py
mac_test/test_offload_lifecycle.py
direct/test_verify_token_memory_history.py
direct/test_verify_lint_local_writes.py
production/test_merge_checkpoint_receipts.py
lint/test_memory_admit.py
mac_test/test_offload_forward.py
direct/test_verify_token_reservation.py
direct/test_verify_lint_taplo.py
direct/test_verify_result_environment.py
mac_test/test_offload_cleanup_results.py
direct/test_verify_token_queue.py
production/test_ci_points.py
review_links/test_review_repairs.py
direct/test_verify_lint_scope.py
direct/test_verify_ssh_targets_retry.py
mac_test/test_failed_probe_mark.py
direct/test_verify_lint_tool_failures.py
direct/test_assign_claude_records.py
direct/test_verify_token_wait.py
direct/test_verify_tree_cancel_reacquire.py
direct/test_detached_tree_cancel.py
direct/test_verify_token_mac_step.py
direct/test_verify_mac_copy_ownership.py
direct/test_verify_mac_disk_leave.py
direct/test_verify_mac_retry_hold.py
direct/test_verify_ssh_targets_results.py
direct/test_assign_claude_follow.py
direct/test_verify_dev_feature_commands.py
direct/test_verify_mac_wait_records.py
direct/test_verify_hold_wait.py
direct/test_verify_lint_edits.py
direct/test_verify_lint_fixes.py
direct/test_verify_final_pass_script.py
direct/test_verify_token_handoff.py
direct/test_verify_tree_cancel_mac.py
direct/test_verify_doc_records.py
direct/test_verify_final_targets.py
direct/test_verify_final_pass.py
direct/test_verify_token_history.py
direct/test_verify_mac_routing_changes.py
direct/test_verify_mac_results.py
direct/test_verify_doc_mac.py
direct/test_verify_doc_recovery.py
direct/test_verify_mac_withdrawal.py
direct/test_verify_release_ack.py
direct/test_review_launcher_style.py
direct/test_verify_mac_routing.py
style/test_style_plan_gate.py
build_queue/test_admission_client_wait.py
direct/test_verify_mac_lifecycle.py
copies/test_copy_guard_sources.py
direct/test_verify_mac_holder_history.py
direct/test_verify_lint_cache_fix_limit.py
direct/test_verify_lint_fix_failures.py
production/test_roles_audit.py
accounts/test_launch_accounts_sources.py
direct/test_review_launcher_delivery.py
direct/test_verify_mac_local_arguments.py
disks/test_disks_page.py
direct/test_verify_token_release.py
direct/test_verify_hold_memory.py
direct/test_verify_hold_lint.py
direct/test_verify_example_edits.py
direct/test_verify_mac_release.py
direct/test_verify_token_fifo.py
direct/test_verify_mac_memory_retry_clock.py
message/test_repeat_guard.py
direct/test_verify_mac_fallback_diagnostics.py
production/test_merge_checkpoint_ledger.py
direct/test_verify_mac_fallback_announcements.py
production/test_merge_checkpoint_tree_cancel.py
direct/test_verify_step_routes_restart.py
direct/test_verify_hold_history.py
direct/test_verify_admission_signals.py
direct/test_verify_step_routes_results.py
direct/test_verify_mac_pacing.py
direct/test_assign_claude_claims.py
direct/test_verify_lint_selection.py
direct/test_verify_step_routes_helpers.py
style/test_style_ledger_findings.py
direct/test_verify_token_signals.py
direct/test_verify_mac_signals.py
direct/test_verify_token_check.py
direct/test_verify_dev_features_defaults.py
direct/test_verify_mac_result_paths.py
buildlog/test_report.py
direct/test_verify_final_pass_untracked.py
direct/test_verify_final_pass_staged.py
direct/test_verify_final_pass_edits.py
direct/test_verify_final_pass_unstaged.py
direct/test_verify_final_pass_commits.py
direct/test_verify_final_pass_records.py
direct/test_verify_final_pass_compiler.py
direct/test_verify_token_build.py
direct/test_verify_tree_cancel_history.py
direct/test_assign_claude_workers.py
production/test_promote_showrunner.py
direct/test_verify_hold_workers.py
direct/test_verify_hold_mac.py
direct/test_review_launcher.py
hooks/test_brp_launch_gate.py
direct/test_verify_mac_release_events.py
buildlog/test_memory_window.py
buildlog/test_rust_release.py
production/test_live_units.py
direct/test_verify_final_pass_failure.py
direct/test_verify_lint_cache_token_loss.py
direct/test_verify_example_dependencies.py
direct/test_verify_mac_configuration.py
direct/test_verify_mac_memory_retry.py
direct/test_verify_mac_memory_decline.py
agents/test_pane_record.py
direct/test_verify_mac_fallback.py
direct/test_verify_mac_local.py
direct/test_review_launcher_trees.py
hooks/test_checkpoint_doc_gate.py
production/test_update_registration_commands.py
direct/test_verify_dev_features.py
direct/test_verify_mac_configuration_errors.py
direct/test_verify_example_acceptance.py
direct/test_assign_claude_accounts.py
hooks/test_direct_turn_wait_hooks.py
whoami/test_worker_usage.py
direct/test_verify_lint_cache_mend.py
direct/test_verify_mac_memory_handoff.py
direct/test_verify_example_commands.py
direct/test_one_launch_path_sources.py
direct/test_verify_example_markers.py
direct/test_verify_mac_memory_excluded.py
style/test_style_ledger_corrections.py
direct/test_verify_example_manifest.py
direct/test_verify_mac_malformed.py
direct/test_verify_mac_pressure.py
production/test_update_registration_answers.py
style/test_style_plan_file_renames.py
build_targets/test_doc_routing.py
notify/test_push_texts_sources.py
production/test_unit_config.py
direct/test_assign_claude_panes.py
direct/test_verify_example_final.py
production/test_unit_effort.py
usage/test_usage_report.py
direct/test_assign_launcher_identity.py
lib/test_package_root.py
message/test_escalate.py
usage/test_outcomes.py
direct/test_assign_claude_probes.py
direct/test_phase_table.py
direct/test_verify_example_cache.py
direct/test_verify_token_ownership.py
production/test_waiting_why.py
direct/test_verify_mac_fixture.py
direct/test_verify_untested_examples.py
agents/test_no_old_model_names.py
bevy_upgrade/test_cli.py
usage/test_collect_mac_recovery.py
buildlog/test_record_rerun.py
production/test_staff_sources.py
buildlog/test_moments.py
direct/test_assign_claude_test_support.py
usage/test_collect_mac_roles.py
production/test_footer_counts.py
direct/test_verify_step_state.py
direct/test_review_launcher_ux.py
production/test_change_routing.py
production/test_showrunner_tree.py
production/test_next_item.py
usage/test_waste_watch.py
direct/test_assign_claude_effort.py
feature_log/test_feature_log.py
style/test_coverage_report.py
direct/test_verify_hold_director.py
buildlog/test_launch_recording.py
direct/test_verify_step_refusal.py
hooks/test_sendmessage_miss.py
production/test_style_units.py
production/test_session_pane.py
production/test_staff_move.py
herdr/test_side_pane.py
buildlog/test_launches.py
buildlog/test_recorder_health.py
buildlog/test_step_row.py
buildlog/test_costs.py
direct/test_assign_claude_door.py
build_hold/test_hold_shortcut.py
agents/test_account_move.py
issue_score/test_reassess.py
whoami/test_agent_notes.py
usage/test_session_start_hook.py
shot_report/test_shot_report.py
style/test_style_plan.py
hooks/test_build_hold_guard.py
buildlog/test_charts.py
agents/test_models_cache.py
style/test_mechanical_classes.py
direct/test_board_process_start.py
hooks/test_change_review_gate.py
production/test_rename_unit_style.py
style/test_finding_sites.py
agents/test_resume_command.py
production/test_unit_operation_panes.py
screen_record/test_screen_record.py
buildlog/test_port_lint.py
feature_log/test_inventory.py
buildlog/test_repo_root_imports.py
buildlog/test_gate_index.py
buildlog/test_sync.py
message/test_send_delivery.py
production/test_showrunner_parent.py
usage/test_collect_processes.py
direct/test_board_reclaim.py
agents/test_remote_control.py
agents/test_probe_inventory.py
style/test_rules.py
hooks/test_tool_output_read.py
direct/test_verify_token_self_hold.py
style/test_style_plan_declarations.py
issue_score/test_score_issues.py
style/test_style_reader_tables.py
direct/test_verify_metadata.py
issue_score/test_apply_labels.py
style/test_style_plan_type_batches.py
direct/test_remove_run_scratch.py
issue_score/test_blind.py
style/test_style_plan_sites.py
direct/test_assign_gate.py
aws_target/test_admin_secrets.py
agents/test_deadline.py
style/test_style_plan_module_owners.py
whoami/test_quota_alert_routing_repeat.py
review_links/test_review_link.py
style/test_candidate_generators.py
production/test_unit_status_output.py
direct/test_assign_claude_claim_follow.py
buildlog/test_memory_records.py
whoami/test_codex_alert_accounts.py
style/test_style_reader.py
style/test_style_plan_batches.py
exclude/test_exclude.py
new_rust_project/test_rust_generate.py
production/test_unit_status_routing.py
direct/test_rerun_lens.py
issue_score/test_evaluate.py
style/test_style_multi_unit.py
copies/test_live_roots_guard.py
message/test_sessions.py
production/test_unit_status.py
build_hold/test_hold_applies.py
style/test_style_footprint.py
style/test_standing_checkpoint.py
release/test_release.py
production/test_unit_status_decisions.py
hooks/test_scratch_guard.py
""".split()


class Sample(NamedTuple):
    cpu: float
    wall: float
    status: int
    tests: int
    reason: str


def cpu() -> float:
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


def sample(tree: Path, module: str, root: Path, old: bool, deadline: float) -> Sample:
    from scripts.production import gate

    path = tree / "scripts" / module
    if not path.is_file():
        return Sample(0, 0, 127, 0, "module absent")
    root.mkdir()
    home = root / "home"
    (home / ".claude").mkdir(parents=True)
    for name in ("scripts", "config"):
        (home / ".claude" / name).symlink_to(tree / name, target_is_directory=True)
    env = gate.test_module_environment(root, dict(os.environ))
    _ = env.pop("PYTHONPATH", None)
    _ = env.pop("PYTHONPYCACHEPREFIX", None)
    env.update(HOME=str(home), CONF_DIR=str(tree / "config"))
    if old:
        env["MERGE_GATE_PARENT_PID"] = str(os.getpid())
    env, descriptors = gate.gate_child_environment(env, ())
    args = [tree / "scripts/lib/py", tree / "scripts/test_times/module_run.py", path.parent, path.name]
    with (root / "output").open("w+") as log:
        start = time.monotonic()
        before = cpu()
        with subprocess.Popen(args, cwd=tree, env=env, pass_fds=descriptors, start_new_session=True,
                              stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT) as process:
            try:
                status = process.wait(timeout=max(1, min(300, deadline - start)))
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                _ = process.wait()
                status = 124
        elapsed = time.monotonic() - start
        used = cpu() - before
    count = 0
    reason = ""
    try:
        count = cast(int, json.loads((root / "test-times.json").read_text())["tests_run"])
    except (OSError, ValueError, KeyError):
        reason = "no test count"
    if status:
        output = (root / "output").read_text(errors="replace").splitlines()
        failures = [line for line in output if line.startswith(("FAIL:", "ERROR:"))]
        errors = [line for line in output if re.match(r"^[\w.]+(?:Error|Exception):", line)]
        reason = "timeout" if status == 124 else " ".join(failures[:1] + errors[:1] or output[-2:])[:320]
    return Sample(round(used, 6), round(elapsed, 6), status, count, reason)


def pair(index: int, folder: Path, parent: Path, deadline: float) -> None:
    # This process runs one child at a time. Its child CPU count excludes the other workers.
    _ = signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT, signal.SIGTERM, signal.SIGHUP})
    module = MODULES[index]
    samples = {}
    with tempfile.TemporaryDirectory(dir=parent) as tmp:
        for name in (("new", "old") if index % 2 else ("old", "new")):
            samples[name] = sample(folder / name, module, Path(tmp) / name, name == "old", deadline)
    print("L643PAIR", json.dumps([module, samples["old"], samples["new"]]), flush=True)


def measure(repo: Path, parent: Path, deadline: float) -> None:
    from scripts.production import gate

    print("L643BOX", os.uname().nodename, os.cpu_count(), JOBS, OLD, NEW, flush=True)
    with tempfile.TemporaryDirectory(dir=repo.parent) as tmp, ExitStack() as cleanup:
        for name, commit in (("old", OLD), ("new", NEW)):
            tree = Path(tmp) / name
            git = ["git", "-C", str(repo), "worktree"]
            _ = subprocess.run([*git, "add", "-q", "--detach", str(tree), commit], check=True, capture_output=True)
            _ = cleanup.callback(subprocess.run, [*git, "remove", "--force", str(tree)], check=True, capture_output=True)
            gate.compile_bytecode(tree)

        def run(index: int) -> str:
            result = subprocess.run([repo / "scripts/lib/py", "-m", "scripts.test_times.l643_pair", "pair", str(index), tmp,
                                     parent, str(deadline)], cwd=repo, capture_output=True, text=True)
            if result.returncode:
                return f"L643ERROR {MODULES[index]} {result.stderr[-600:]}"
            return result.stdout.strip()

        with ThreadPoolExecutor(max_workers=JOBS) as workers:
            jobs = [workers.submit(run, i) for i in range(len(MODULES))]
            for job in as_completed(jobs):
                print(job.result(), flush=True)


def report(log: Path) -> None:
    rows: dict[str, tuple[Sample, Sample]] = {}
    for line in log.read_text(errors="replace").splitlines():
        if "L643PAIR [" in line:
            module, old, new = cast(tuple[str, Sample, Sample], json.loads(line.split("L643PAIR ", 1)[1]))
            rows[module] = (Sample(*old), Sample(*new))
    good: list[tuple[str, Sample, Sample]] = []
    for name in MODULES:
        if name not in rows:
            print("missing", name)
            continue
        a, b = rows[name]
        if a.status or b.status or not a.tests or not b.tests:
            print("excluded", name, a, b)
        else:
            good.append((name, a, b))
    if not good:
        return
    old_total = sum(a.cpu for _, a, _ in good)
    new_total = sum(b.cpu for _, _, b in good)
    print("pairs", len(good), "old", old_total, "new", new_total, "ratio", new_total / old_total,
          "median", statistics.median(b.cpu / a.cpu for _, a, b in good),
          "equal counts", sum(a.tests == b.tests for _, a, b in good))
    print("module old_cpu new_cpu delta ratio old_tests new_tests old_wall new_wall")
    for name, a, b in sorted(good, key=lambda r: r[1].cpu - r[2].cpu):
        print(f"{name} {a.cpu:.2f} {b.cpu:.2f} {b.cpu-a.cpu:.2f} {b.cpu/a.cpu:.2f} "
              + f"{a.tests} {b.tests} {a.wall:.2f} {b.wall:.2f}")


if __name__ == "__main__":
    if sys.argv[1] == "pair":
        pair(int(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4]), float(sys.argv[5]))
    else:
        report(Path(sys.argv[1]))
