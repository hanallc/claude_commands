"""Compare ticket plans on the same Git and ledger fixtures."""

import io
import json
import subprocess
import tempfile
from pathlib import Path
from collections.abc import Generator
from contextlib import contextmanager, nullcontext, redirect_stdout
from typing import final
from unittest import mock

from scripts.direct import phase_reservation
from scripts.style import _rule_request, style_config, style_ledger, style_plan
from scripts.style.style_plan_test_support import StylePlanFixture, require_installed_selector


@contextmanager
def _simulated_planner() -> Generator[mock.Mock]:
    """Simulate the Rust reader session and keep the fixture ledger in Python."""
    config = mock.Mock(wraps=style_config, ReaderSource=style_config.ReaderSource,
                       ticket_source=mock.Mock(return_value=style_config.ReaderSource.RUST))
    with (mock.patch.object(style_plan, "style_config", config),
          mock.patch.object(_rule_request, "session", side_effect=nullcontext),
          mock.patch.object(style_plan, "_ticket_work") as plan):
        yield plan


@final
class TicketWorkTests(StylePlanFixture):
    def test_proposal_widen_gate_verify_and_checkpoint_match(self) -> None:
        require_installed_selector()
        results: list[object] = []
        for source in style_config.ReaderSource:
            case = TicketWorkTests()
            root = Path(case.enterContext(tempfile.TemporaryDirectory())) / "case"
            _ = case.enterContext(mock.patch.object(TicketWorkTests, "fixture_root", root))
            try:
                case.setUp()
                ticket = case.approved_reference_ticket()
                destination = case.sources[1]
                with (mock.patch.object(style_config, "ticket_source", return_value=source),
                      mock.patch.object(style_plan, "run_verification_step",
                                        return_value=subprocess.CompletedProcess([], 0)) as runner,
                      case.ledger() as ledger):
                    ledger.ticket_assign(ticket, "main")
                    _ = ledger.ticket_base(ticket)
                    case.widen_for_pipeline(ticket, destination)
                    case.write(destination, "fn read() { Outcome::NewName; }\n")
                    gate = case.reference_gate(ticket)
                    self.assertEqual(gate, (0, "approved proposal\n"))
                    self.assertEqual(style_plan.verify_ticket(case.repo, ticket), 0)
                    self.assertEqual(runner.call_count, 3)
                    checkpoint = case.commit()
                    ledger.ticket_checkpoint(ticket, checkpoint)
                    saved = ledger.ticket_get(ticket)
                    self.assertEqual(saved["checkpoint"], checkpoint)
                    self.assertEqual(saved["state"], "checkpointed")
                    results.append((gate, [call.args[1:] for call in runner.call_args_list],
                                    [entry["path"] for entry in saved["widened"]], saved["state"]))
            finally:
                case.tearDown()
                case.doCleanups()
        self.assertEqual(results[0], results[1])

    def test_verification_plans_select_the_same_packages_and_workspace(self) -> None:
        require_installed_selector()
        ticket = self.verification_ticket()
        _ = (self.unit / self.sources[2]).write_text("pub fn another_crate() {}\n")
        for packages in (("alpha", "beta"), ("",)):
            if packages == ("",):
                _ = (self.unit / "Cargo.lock").write_text("version = 4\n")
            for source in style_config.ReaderSource:
                with (self.subTest(source=source, packages=packages),
                      mock.patch.object(style_config, "ticket_source", return_value=source),
                      mock.patch.object(style_plan, "run_verification_step",
                                        return_value=subprocess.CompletedProcess([], 0)) as runner):
                    self.assertEqual(style_plan.verify_ticket(self.unit, ticket), 0)
                    self.assertEqual(runner.call_args_list, [mock.call(self.unit, stage, package)
                                     for stage in ("check", "lint", "test") for package in packages])

    def test_malformed_verification_plan_cannot_skip_a_stage(self) -> None:
        ticket = self.verification_ticket()
        with _simulated_planner() as plan, mock.patch.object(style_plan, "run_verification_step") as runner:
            tree = self.git("rev-parse", "HEAD^{tree}", cwd=self.unit)
            plan.return_value = {"tree": tree, "steps": [{"stage": "check", "package": "alpha"}]}
            with self.assertRaisesRegex(style_ledger.CheckCouldNotRun, "incomplete"):
                _ = style_plan.verify_ticket(self.unit, ticket)
            runner.assert_not_called()

    def test_coverage_gate_reports_missing_cells_then_checks_the_same_footprint(self) -> None:
        require_installed_selector()
        ticket = self.verification_ticket()
        with self.ledger() as ledger:
            rule, = ledger.ticket_get(ticket)["rules"]
        path = self.sources[0]
        for judged in (False, True):
            if judged:
                self.record(rule, path, self.tip, ticket)
            for source in style_config.ReaderSource:
                output = io.StringIO()
                with (self.subTest(source=source, judged=judged), redirect_stdout(output),
                      mock.patch.object(style_config, "ticket_source", return_value=source)):
                    status = style_plan.gate(self.unit, ticket)
                    self.assertEqual((status, output.getvalue()), (0, "mechanical\n") if judged else
                                     (1, f"unjudged: {rule} {path}\n"))

    def test_proposal_gate_accepts_proved_references_and_refuses_other_edits(self) -> None:
        require_installed_selector()
        path = self.sources[1]
        self.write(path, "fn read() { Outcome::OldName; }\n")
        _ = self.commit()
        ticket = self.approved_reference_ticket()
        for extra in ("", "fn unrelated() {}\n"):
            self.write(path, "fn read() { Outcome::NewName; }\n" + extra)
            for source in style_config.ReaderSource:
                with (self.subTest(source=source, extra=extra),
                      mock.patch.object(style_config, "ticket_source", return_value=source)):
                    expected = (1, f"review: files outside approved findings: {path} "
                                + "(change is not an approved rename reference)\n") if extra else (0, "approved proposal\n")
                    self.assertEqual(self.reference_gate(ticket), expected)

    def test_recovery_resumes_from_parent_or_checkpoint_and_refuses_another_head(self) -> None:
        require_installed_selector()
        publication = style_ledger.PendingPublication("1", "refs/heads/main", "base", "saved",
                                                      (self.sources[0],), str(self.root), "17")
        with self.ledger() as ledger:
            for source in style_config.ReaderSource:
                for head in ("base", "saved", "other"):
                    for kind in (phase_reservation.ACTIVE, phase_reservation.PENDING, ""):
                        with (self.subTest(source=source, head=head, kind=kind),
                              mock.patch.object(style_config, "ticket_source", return_value=source),
                              mock.patch.object(style_plan, "git", return_value=head) as git,
                              mock.patch.object(style_plan, "update_ticket_index") as index,
                              mock.patch.object(phase_reservation, "read_state", side_effect=[{"kind": kind}, {}]),
                              mock.patch.object(phase_reservation, "committed") as mark,
                              mock.patch.object(phase_reservation, "release_held") as release,
                              mock.patch.object(ledger, "ticket_checkpoint") as checkpoint,
                              mock.patch.object(ledger, "finish_publication") as finish):
                            if head == "other":
                                with self.assertRaisesRegex(style_ledger.LedgerError, "parent or checkpoint"):
                                    _ = style_plan.complete_publication(self.repo, ledger, publication)
                                self.assertEqual(git.call_count, 1)
                                index.assert_not_called()
                                checkpoint.assert_not_called()
                                finish.assert_not_called()
                                continue
                            self.assertEqual(style_plan.complete_publication(self.repo, ledger, publication), "saved")
                            self.assertEqual(git.call_count, 3 if head == "base" else 2)
                            index.assert_called_once_with(self.repo, publication)
                            self.assertEqual(mark.call_count, int(kind == phase_reservation.ACTIVE))
                            checkpoint.assert_called_once_with("1", "saved", str(self.root), "17")
                            self.assertEqual(release.call_count, int(bool(kind)))
                            finish.assert_called_once_with(publication)

    def test_incomplete_recovery_cannot_move_the_branch(self) -> None:
        publication = style_ledger.PendingPublication("1", "refs/heads/main", "base", "saved",
                                                      (self.sources[0],), str(self.root), "17")
        with (self.ledger() as ledger,
              mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST),
              mock.patch.object(style_plan, "git", return_value="base") as git,
              mock.patch.object(style_plan, "_ticket_work", return_value={"next": "resume", "operations": ["move_head"]})):
            with self.assertRaisesRegex(style_ledger.CheckCouldNotRun, "invalid publication plan"):
                _ = style_plan.complete_publication(self.repo, ledger, publication)
            git.assert_called_once_with(self.repo, "rev-parse", "HEAD")

    def test_widen_updates_only_the_latest_matching_dispatch_and_restores_missing_paths(self) -> None:
        require_installed_selector()
        ticket = self.approved_reference_ticket()
        with self.ledger() as ledger:
            ledger.ticket_assign(ticket, "main")
        worker = "impl2"
        destination = "crates/alpha/src/extra.rs"
        for source in style_config.ReaderSource:
            with (self.subTest(source=source), redirect_stdout(io.StringIO()),
                  mock.patch.object(style_config, "ticket_source", return_value=source)):
                run = self.root / source.value
                phase = run / "phases" / "17"
                phase.mkdir(parents=True)
                with mock.patch.object(style_plan, "_ticket_work") as planner:
                    style_plan.widen_live_dispatch(run, ticket, (destination,))
                    planner.assert_not_called()
                self.assertFalse(list(phase.iterdir()))
                state = {"pass": {worker: {"status": "active", "kind": "impl", "phase": {"id": "17", "title": ticket}}}}
                _ = (run / "progress_history_state.json").write_text(json.dumps(state))
                with self.assertRaisesRegex(style_ledger.LedgerError, "no path manifest"):
                    style_plan.widen_live_dispatch(run, ticket, (destination,))
                original = {"worker": worker, "paths": [self.sources[0]], "extra": "keep"}
                older = phase / "dispatch_2_paths.json"
                current = phase / "dispatch_10_paths.json"
                other = phase / "dispatch_11_paths.json"
                _ = older.write_text(json.dumps(original))
                _ = current.write_text(json.dumps(original))
                _ = other.write_text(json.dumps({**original, "worker": "other"}))
                _ = (phase / "files").write_text("existing.rs\n")
                paths = phase / "ticket-paths.txt"
                for _attempt in range(2):
                    style_plan.widen(self.repo, ticket, (destination,), "add tests", worker, session_dir=str(run))
                    expected = [self.sources[0], destination]
                    self.assertEqual(paths.read_text().splitlines(), expected)
                    self.assertEqual((phase / "files").read_text().splitlines(), ["existing.rs", *expected])
                    self.assertEqual(current.read_text(), json.dumps({**original, "paths": expected}))
                    self.assertEqual(older.read_text(), json.dumps(original))
                    self.assertEqual(other.read_text(), json.dumps({**original, "worker": "other"}))
                    with mock.patch.object(style_plan, "atomic_write") as write:
                        style_plan.widen_live_dispatch(run, ticket, (destination,))
                        write.assert_not_called()
                    paths.unlink()

    def test_gate_requires_a_proof_for_each_selected_rename(self) -> None:
        ticket, _ = self.approved_binding_ticket("fn label(g: usize) { read(g); }\n", ((1, "g", "count"),), save_base=True)
        self.write(self.sources[0], "fn label(count: usize) { read(count); }\n")
        with self.ledger() as ledger:
            revision = ledger.selection_revision()
        reply = {"next": "rename_proofs", "revision": "absent" if revision is None else {"revision": revision},
                 "findings": {}}
        with _simulated_planner() as plan, mock.patch.object(_rule_request, "in_setup", return_value=True):
            plan.return_value = reply
            status, output = self.reference_gate(ticket)
            self.assertEqual(status, 2, output)
            self.assertIn("rename proofs do not match", output)

    def test_gate_records_a_blocked_local_rename_from_the_snapshot(self) -> None:
        require_installed_selector()
        source = "fn label(count: usize) {\n    map(|g| g + 1);\n}\n"
        ticket, ids = self.approved_binding_ticket(source, ((2, "g", "count"),), save_base=True)
        self.write(self.sources[0], source.replace("|g| g", "|count| count"))
        for reader in style_config.ReaderSource:
            with self.subTest(reader=reader), mock.patch.object(style_config, "ticket_source", return_value=reader):
                status, output = self.reference_gate(ticket)
                self.assertEqual(status, 1, output)
                self.assertIn(f"{ids[0]}: rename blocked by outer binding 'count' at line 1", output)
