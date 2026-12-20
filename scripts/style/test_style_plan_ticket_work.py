"""Compare ticket plans on the same Git and ledger fixtures."""

import subprocess
from unittest import mock

from scripts.style import style_config, style_ledger, style_plan
from scripts.style.style_plan_test_support import StylePlanFixture, require_installed_selector


class TicketWorkTests(StylePlanFixture):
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
        with (mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST),
              mock.patch.object(style_plan, "run_verification_step") as runner,
              mock.patch.object(style_plan, "_ticket_work") as plan):
            tree = self.git("rev-parse", "HEAD^{tree}", cwd=self.unit)
            plan.return_value = {"tree": tree, "steps": [{"stage": "check", "package": "alpha"}]}
            with self.assertRaisesRegex(style_ledger.CheckCouldNotRun, "incomplete"):
                _ = style_plan.verify_ticket(self.unit, ticket)
            runner.assert_not_called()
