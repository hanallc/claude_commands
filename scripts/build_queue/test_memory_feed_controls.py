"""Test memory feed controls."""
from __future__ import annotations
from typing import ClassVar, cast, override
from scripts.build_queue.test_memory_feed_render import BuildsPageProofFixture, setUpModule as setUpModule


KILL_CELLS = ("A1", "A2", "A3", "B1", "B2", "B3", "B3-no-offer", "C1", "C2", "C3", "D1", "D2", "D2-retry", "D3",
              "R1", "R2", "R3", "S1", "S2", "S3", "U1", "U2")


class BuildsPageProofTests(BuildsPageProofFixture):
    kill_cell_results: ClassVar[dict[str, str] | None] = None

    focus_checks: ClassVar[dict[str, str] | None] = None

    @classmethod
    @override
    def setUpClass(cls) -> None:
        cls.focus_checks = None
        super().setUpClass()

    def check_focus(self, name: str) -> None:
        results = type(self).focus_checks
        if results is None:
            _, verdict = self.run_page_proof(gate=True, mode="--focus-controls")
            results = cast(dict[str, str], verdict["proofs"])
            type(self).focus_checks = results
        self.assertIn(name, results, name)
        self.assertEqual(results[name], "pass", f"{name}: {results[name]}")

    def test_stage_shows_the_next_planned_step(self) -> None:
        _, verdict = self.run_page_proof(gate=True, mode="--step-count-shot")
        self.assertEqual(verdict.get("stage"), "step 2 of 4")

    def test_builds_updates_keep_the_new_item_draft(self) -> None:
        self.check_focus("New item focus")

    def test_builds_cap_refresh_eases_the_chart_and_table(self) -> None:
        _, verdict = self.run_page_proof(gate=True, mode="--cap-motion")
        self.assertEqual(verdict.get("proof"), "Cap motion")

    def test_builds_updates_restore_focus_to_a_replaced_swap_button(self) -> None:
        self.check_focus("Swap focus")

    def test_builds_ignores_parent_space_after_focus_moves_to_a_control(self) -> None:
        self.check_focus("Parent Space")

    def test_builds_shows_the_refusal_after_a_long_queue_drag(self) -> None:
        _, verdict = self.run_page_proof(gate=True, mode="--queue-conflict")
        self.assertEqual(verdict.get("proof"), "Queue conflict")

    def test_both_builds_tables_use_the_same_kill_control(self) -> None:
        directory, verdict = self.run_page_proof(gate=True, mode="--kill-control")
        self.assertEqual(verdict.get("proof"), "Kill control")
        self.assertEqual(list(directory.glob("*.png")), [])

    def test_every_running_test_run_row_with_a_stop_route_shows_kill(self) -> None:
        # The Mac and GPU Verify rows use the same control. CI needs a job cancellation route.
        _, verdict = self.run_page_proof(gate=True, mode="--kill-every-row")
        self.assertEqual(verdict.get("rows"), [["row:every-verify", "Kill this run"], ["row:every-aws", "Kill this run"],
                                               ["row:every-guest", "Kill this run"], ["row:every-gpu", "Kill this run"],
                                               ["row:every-mac", "Kill this run"], ["row:every-ci-linux", None],
                                               ["row:every-ci-mac", None], ["outside:ffff", "Kill this run"]])

    def check_kill_cell(self, cell: str) -> None:
        # One browser checks every Kill cell, each on a fresh page. Each test reads the result of its own cell.
        results = BuildsPageProofTests.kill_cell_results
        if results is None:
            _, verdict = self.run_page_proof(gate=True, mode="--kill-cell", kill_cell=",".join(KILL_CELLS))
            results = cast(dict[str, str], verdict.get("cells"))
            BuildsPageProofTests.kill_cell_results = results
        self.assertEqual(results.get(cell), "pass", results.get(cell))

    def test_failed_kill_read_without_submission_shows_unavailable(self) -> None:
        self.check_kill_cell("A1")

    def test_failed_kill_read_with_open_post_shows_unavailable(self) -> None:
        self.check_kill_cell("A2")

    def test_failed_kill_read_hides_the_submission_error(self) -> None:
        self.check_kill_cell("A3")

    def test_kill_row_with_only_an_offer_shows_the_button(self) -> None:
        self.check_kill_cell("B1")

    def test_first_kill_shows_stopping_before_the_save(self) -> None:
        self.check_kill_cell("B2")

    def test_kill_error_without_a_record_survives_a_redraw(self) -> None:
        self.check_kill_cell("B3")

    def test_kill_strip_shows_the_same_status_as_the_table(self) -> None:
        _, verdict = self.run_page_proof(gate=True, mode="--kill-strip")
        self.assertEqual(verdict.get("cells"), ["B2", "B3", "C1", "C2", "C3", "D1", "D2", "D3"])

    def test_kill_error_without_an_offer_stays_without_a_button(self) -> None:
        self.check_kill_cell("B3-no-offer")

    def test_saved_unconfirmed_kill_without_an_item_shows_the_result(self) -> None:
        self.check_kill_cell("C1")

    def test_kill_retry_with_the_old_record_shows_stopping(self) -> None:
        self.check_kill_cell("C2")

    def test_kill_retry_error_overrides_the_old_record(self) -> None:
        self.check_kill_cell("C3")

    def test_new_saved_kill_without_an_item_shows_the_result(self) -> None:
        self.check_kill_cell("D1")

    def test_new_saved_kill_overrides_a_stalled_post(self) -> None:
        self.check_kill_cell("D2")

    def test_new_unconfirmed_kill_permits_retry_while_the_first_post_is_open(self) -> None:
        self.check_kill_cell("D2-retry")

    def test_new_saved_kill_hides_the_refused_post_error(self) -> None:
        self.check_kill_cell("D3")

    def test_the_next_dialog_shows_the_words_of_a_refused_kill_also_after_a_reload(self) -> None:
        self.check_kill_cell("R1")

    def test_a_reload_keeps_typed_kill_words_and_the_words_of_a_kill_without_a_reply(self) -> None:
        self.check_kill_cell("R2")

    def test_an_accepted_kill_leaves_no_words(self) -> None:
        self.check_kill_cell("R3")

    def test_a_refused_kill_keeps_its_words_when_the_browser_cannot_store_them(self) -> None:
        self.check_kill_cell("S1")

    def test_a_kill_shows_its_words_until_the_server_has_them_when_the_browser_cannot_store_them(self) -> None:
        self.check_kill_cell("S2")

    def test_a_kill_without_a_reply_waits_under_the_outage_page(self) -> None:
        self.check_kill_cell("S3")

    def test_undo_of_a_held_kill_keeps_the_run(self) -> None:
        self.check_kill_cell("U1")

    def test_a_held_kill_leaves_after_the_undo_time(self) -> None:
        self.check_kill_cell("U2")

    def test_gate_flag_keeps_the_queue_rows_proof_mode(self) -> None:
        directory, verdict = self.run_page_proof(gate=True, mode="--queue-rows")
        self.assertIn("rows", verdict)
        self.assertTrue((directory / "after-edge.png").is_file())
        self.assertTrue((directory / "after.png").is_file())

    def test_outside_queue_page_renders_the_command_table(self) -> None:
        directory, verdict = self.run_page_proof(gate=True, mode="--outside-queue")
        self.assertEqual(verdict.get("rows"), 2)
        self.assertTrue((directory / "i390-page-after-dark.png").is_file())
