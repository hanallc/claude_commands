#!/usr/bin/env python3
"""Work Order validation: the optional Workers field and lettered phases."""

from __future__ import annotations

import tempfile
import textwrap
import unittest
from pathlib import Path


from scripts.berth.work_order import (  # noqa: E402
    EveryWorkOrderSelection,
    ExactPhaseSelection,
    ValidatedWorkOrder,
    WorkOrderSelection,
    WorkOrderValidationError,
    _validated_orders,  # pyright: ignore[reportPrivateUsage]
)


def _plan(workers_block: str) -> str:
    # Dedent the template before substituting: an interpolated block at column
    # zero would otherwise defeat the common-prefix strip and leave every
    # heading indented.
    template = textwrap.dedent(
        """\
        # Feature

        > **Status: IMPLEMENTATION PLAN — phased, direct-ready.** one line

        ## Delegation Context

        - **Project:** demo

        ## Phases

        ### Phase 1 — Replay  · status: todo

        #### Work Order

        **Goal:** replay works.

        **Spec:**
        Replay the log.

        **Files:**
        - `src/replay.rs` — the replay loop
        @@WORKERS@@
        **Acceptance gate:** `bash ~/.claude/scripts/direct/verify.sh test demo`
        """
    )
    return template.replace("@@WORKERS@@", workers_block)


class WorkersFieldTest(unittest.TestCase):
    def _validate(self, workers_block: str) -> None:
        with tempfile.TemporaryDirectory() as root:
            plan = Path(root) / "plan.md"
            _ = plan.write_text(_plan(workers_block), encoding="utf-8")
            _ = _validated_orders(str(plan), Path(root), ExactPhaseSelection("1"))

    def test_outside_plan_requires_an_absolute_path(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            repository = Path(root) / "checkout"
            repository.mkdir()
            plan = Path(root) / "plan.md"
            _ = plan.write_text(_plan(""), encoding="utf-8")
            selection = ExactPhaseSelection("1")
            path, orders = _validated_orders(str(plan), repository, selection)
            self.assertEqual(path, str(plan))
            self.assertEqual(orders[0].phase, "1")
            with self.assertRaisesRegex(WorkOrderValidationError, "outside the repository"):
                _ = _validated_orders("../plan.md", repository, selection)

    def test_absent_workers_validates(self) -> None:
        self._validate("")

    def test_present_workers_validates(self) -> None:
        self._validate(
            textwrap.dedent(
                """
                **Workers:** 1 writer + 1 tester — everything lands in `src/replay.rs`
                - `impl` — `src/replay.rs`
                - `test` — `tests/replay.rs`, from Spec
                """
            )
        )

    def test_empty_workers_fails(self) -> None:
        with self.assertRaises(WorkOrderValidationError) as caught:
            self._validate("\n**Workers:**\n")
        self.assertIn("empty **Workers:** section", " ".join(caught.exception.errors))

    def test_in_flight_plan_with_the_old_field_still_validates(self) -> None:
        self._validate("\n**Seats:** 2 writers\n- `impl` — `src/replay.rs`\n")

    def test_old_field_is_not_validated_as_a_worker_assignment(self) -> None:
        self._validate("\n**Seats:**\n")


def _phase(identifier: str) -> str:
    return textwrap.dedent(
        f"""\
        ### Phase {identifier} — Replay  · status: todo

        #### Work Order

        **Goal:** phase {identifier} works.

        **Spec:**
        Replay the log.

        **Files:**
        - `src/phase_{identifier}.rs` — the replay loop

        """
    )


class LetteredPhaseTest(unittest.TestCase):
    def _orders(
        self, identifiers: tuple[str, ...], selection: WorkOrderSelection
    ) -> tuple[ValidatedWorkOrder, ...]:
        with tempfile.TemporaryDirectory() as root:
            plan = Path(root) / "plan.md"
            _ = plan.write_text(
                "# Feature\n\n## Phases\n\n" + "".join(_phase(i) for i in identifiers),
                encoding="utf-8",
            )
            _, orders = _validated_orders(str(plan), Path(root), selection)
            return orders

    def test_lettered_phase_validates(self) -> None:
        for identifier in ("1", "4b", "46c", "44al", "14.5", "D0a", "N4", "N4b", "N15", "S1", "M3", "5p2", "5p12"):
            with self.subTest(identifier=identifier):
                orders = self._orders((identifier,), EveryWorkOrderSelection())
                self.assertEqual([order.phase for order in orders], [identifier])

    def test_a_result_of_a_sequenced_plan_is_selected_by_its_item_number(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plan = Path(root) / "plan.md"

            def item(number: str) -> str:
                return _phase(number).replace("### Phase", "### Item").replace("  · status: todo", "\n**After:** none")

            broken = item("13").replace("Item 13 — Replay", "Item — Broken")
            for separator, middle in ((" ", ""), ("  ", broken), ("\t", broken)):
                with self.subTest(separator=separator):
                    text = item("12") + middle + item("120")
                    _ = plan.write_text(text.replace("### Item", f"###{separator}Item"))
                    _, orders = _validated_orders(str(plan), Path(root), ExactPhaseSelection("12"))
                    self.assertEqual([order.goal for order in orders], ["phase 12 works."])

    def test_fenced_item_keeps_the_files_of_the_phase(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plan = Path(root) / "plan.md"
            example = "```markdown\n### Item 12 — An example\n#### Work Order\n```"
            _ = plan.write_text(_phase("1").replace("Replay the log.", example))
            _, orders = _validated_orders(str(plan), Path(root), EveryWorkOrderSelection())
        order, = orders
        self.assertIn(example, order.specification)
        self.assertEqual([entry.path for entry in order.files], ["src/phase_1.rs"])

    def test_work_order_rejects_a_bare_word_as_a_phase_id(self) -> None:
        for identifier in ("N", "Review"):
            with self.subTest(identifier=identifier), self.assertRaises(WorkOrderValidationError):
                _ = self._orders((identifier,), EveryWorkOrderSelection())

    def test_selection_picks_only_its_own_phase(self) -> None:
        for selector, other in (
            ("46", "46c"),
            ("46c", "46"),
            ("1", "14.5"),
            ("4b", "4"),
            ("44al", "44a"),
            ("14.5", "14"),
            ("D0a", "D0"),
            ("N4", "N4b"),
            ("N4b", "N4"),
            ("N15", "N1"),
            ("S1", "S15"),
            ("M3", "M30"),
            ("5p2", "5p12"),
            ("5p12", "5p2"),
        ):
            with self.subTest(selector=selector, other=other):
                orders = self._orders((other, selector), ExactPhaseSelection(selector))
                self.assertEqual([order.phase for order in orders], [selector])
                self.assertEqual(orders[0].goal, f"phase {selector} works.")

    def test_selection_rejects_a_phase_id_that_matches_only_a_prefix(self) -> None:
        for selector, other in (("46", "46c"), ("N4", "N4b")):
            with self.subTest(selector=selector):
                with self.assertRaises(WorkOrderValidationError) as caught:
                    _ = self._orders((other,), ExactPhaseSelection(selector))
                self.assertIn(f"no Work Order matches phase selector {selector!r}", caught.exception.errors)


if __name__ == "__main__":
    _ = unittest.main()
