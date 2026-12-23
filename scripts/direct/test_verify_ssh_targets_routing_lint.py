"""Check SSH routing with private verification processes."""
from __future__ import annotations

from unittest import mock

from scripts.build_queue import admission_protocol as wire, admission_service as service, placement
from scripts.build_queue.admission_records import GIB
from scripts.direct.verify_routing_test_support import VerifySshRoutingFixture
from scripts.lint.memory_test_support import write_config_fixture


class VerifySshRoutingTests(VerifySshRoutingFixture):
    def test_hana_gpu_lint_repair_and_judgment_skip_the_memory_line(self) -> None:
        helper, proof = self.gpu_lint_fixture()
        _ = self.admission.occupy_host()
        self.admission.free(32 * GIB)
        self.admission.hold_starts()
        previous = self.admission.server.handle_request
        rule = self.admission.server._machine_rule  # pyright: ignore[reportPrivateUsage]
        local_admissions: list[tuple[wire.AdmitRequest, bool, list[wire.Reply]]] = []

        def pinned_only(request: wire.Request, connection: service.Connection | service.NoConnection
                        ) -> wire.Request | wire.Refused | wire.PlacementWait:
            # The queue applies the producer's pin, so the test reads the request that the queue made (L2602 part a).
            ruled = rule(request, connection)
            if isinstance(ruled, wire.PlacementRequest) and ruled.constraints.selection != placement.PinnedHost("hana-gpu"):
                return wire.Refused("A Hana GPU run entered the natedev line")
            return ruled

        _ = self.enterContext(mock.patch.object(self.admission.server, "_machine_rule", side_effect=pinned_only))

        def observe(request: wire.Request,
                    connection: service.Connection | service.NoConnection = service.NO_CONNECTION) -> list[wire.Reply]:
            replies = previous(request, connection)
            if isinstance(request, wire.AdmitRequest):
                holds_claim = any(isinstance(saved.holder, placement.ClaimHolderIdentity)
                                  and (saved.holder.pid, saved.holder.start_time) == (request.owner.pid, request.owner.start_time)
                                  and isinstance(saved.permission, placement.PermissionConsumed)
                                  for saved in self.admission.server.assignments.values())
                local_admissions.append((request, holds_claim, replies))
            return replies

        for args, expected in (
            (("lint", "--check"), ["local mend False", "box clippy "]),
            (("lint",), ["local mend True", "box clippy mend", "local clippy True", "box clippy mend,clippy"]),
            (("test", "sample"), ["box nextest "]),
            (("build", "sample"), ["box build "]),
            (("final",), ["box check ", "box nextest "]),
        ):
            with self.subTest(args=args), mock.patch.object(self.admission.server, "handle_request", side_effect=observe):
                proof.unlink(missing_ok=True)
                for tool in ("mend", "clippy"):
                    (self.root / (tool + "-repair")).unlink(missing_ok=True)
                local_admissions.clear()
                result = self.verify(*args, "--target", "hana-gpu", "--no-cache",
                                     extra={"BUILD_TARGETS_SCRIPT": str(helper)})
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                self.assertEqual(proof.read_text().splitlines(), expected)
                self.assertEqual(len({request.owner for request, _, _ in local_admissions}), len(expected))
                self.assertTrue(all(holds_claim for _, holds_claim, _ in local_admissions))
                self.assertFalse(any(isinstance(reply, wire.Wait) for _, _, replies in local_admissions for reply in replies))
                self.assertNotIn("waiting for memory", output)

        _ = write_config_fixture(self.root / "build_targets.conf", "enabled.hana-gpu=off\n")
        proof.unlink(missing_ok=True)
        local_admissions.clear()
        with mock.patch.object(self.admission.server, "handle_request", side_effect=observe):
            result = self.verify("lint", "--target", "hana-gpu", "--no-cache",
                                 extra={"BUILD_TARGETS_SCRIPT": str(helper)})
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 2, output)
        self.assertIn("cloud gates are off", output)
        self.assertFalse(proof.exists())
        self.assertEqual(local_admissions, [])
