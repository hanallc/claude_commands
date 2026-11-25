"""Exact source moves for the tests that name new step one rows."""

from scripts.lib.step_one_moves import CannotMove, MoveSpec, Replacement


ROWS: tuple[MoveSpec, ...] = (
    MoveSpec(
        'free_now', 3,
        'scripts.mac_test.test_mac_test.MacTestCommandTests.test_disabled_guest_returns_before_scope_and_claim_reads',
        'scripts/mac_test/mac_test.py',
        Replacement(
            (
                '        if not eligibility.mac_linux_enabled(conf.read("build_targets")):\n'
                '            return "off"\n'
                '        if not recover_mac_backoff and isinstance(eligibility.read_backoff(time.time(), paths.target),\n'
                '                                                   eligibility.ActiveBackoff):\n'
                '            return "backoff"\n'
            ),
            (
                '        guest_backoff = not recover_mac_backoff and isinstance(\n'
                '            eligibility.read_backoff(time.time(), paths.target), eligibility.ActiveBackoff)\n'
                '        if not eligibility.mac_linux_enabled(conf.read("build_targets")):\n'
                '            return "off"\n'
                '        if guest_backoff:\n'
                '            return "backoff"\n'
            ),
        ),
    ),
    MoveSpec(
        'free_now', 6,
        'scripts.mac_test.test_step_one_faults.MacCapacityFaultTests.test_linux_capacity_uses_the_accepted_registry_entry',
        'scripts/mac_test/mac_test.py',
        CannotMove('The backoff exit needs the active timer result from this read.'),
        (
            'scripts.mac_test.test_step_one_faults.MacCapacityFaultTests.test_registered_mac_capacity_uses_the_accepted_registry_entry',
        ),
    ),
    MoveSpec(
        'free_now', 13,
        'scripts.mac_test.test_mac_test.MacTestCommandTests.test_native_guest_requires_scope_before_block_or_claim_reads',
        'scripts/mac_test/mac_test.py',
        Replacement(
            (
                '    if guest and not isinstance(scope, RepositoryScope):\n'
                '        return "state"\n'
                '    try:\n'
                '        block = blocking_claim_block(paths, session)\n'
            ),
            (
                '    try:\n'
                '        block = blocking_claim_block(paths, session)\n'
                '        if guest and not isinstance(scope, RepositoryScope):\n'
                '            return "state"\n'
            ),
        ),
    ),
    MoveSpec(
        'free_now', 15,
        'scripts.mac_test.test_step_one_faults.MacCapacityFaultTests.test_valid_block_precedes_an_unreadable_mac_claim',
        'scripts/mac_test/mac_test.py',
        Replacement(
            (
                '        if not isinstance(block, NoMacBlock):\n'
                '            return "blocked"\n'
                '        claims = read_claims(paths)\n'
            ),
            (
                '        claims = read_claims(paths)\n'
                '        if not isinstance(block, NoMacBlock):\n'
                '            return "blocked"\n'
            ),
        ),
    ),
    MoveSpec(
        'free_now', 20,
        'scripts.mac_test.test_step_one_faults.MacCapacityFaultTests.test_linux_capacity_uses_the_accepted_registry_entry',
        'scripts/mac_test/mac_test.py',
        CannotMove('The busy exit uses the timer read in this row.'),
        (
            'scripts.mac_test.test_step_one_faults.MacCapacityFaultTests.test_registered_mac_capacity_uses_the_accepted_registry_entry',
        ),
    ),
    MoveSpec(
        'free_now', 24,
        'scripts.mac_test.test_step_one_faults.MacCapacityFaultTests.test_mac_copy_gives_way_after_a_transient_process_read_error',
        'scripts/mac_test/mac_test.py',
        CannotMove('The overlap helper receives the active claims after this copy exemption.'),
    ),
    MoveSpec(
        'free_now', 31,
        'scripts.mac_test.test_step_one_faults.MacCapacityFaultTests.test_linux_capacity_uses_the_accepted_registry_entry',
        'scripts/mac_test/mac_test.py',
        CannotMove('The failed-probe exit uses the result of this read.'),
        (
            'scripts.mac_test.test_step_one_faults.MacCapacityFaultTests.test_registered_mac_capacity_uses_the_accepted_registry_entry',
        ),
    ),
    MoveSpec(
        'free_now', 33,
        'scripts.mac_test.test_mac_test.MacTestCommandTests.test_native_guest_checks_failed_probe_and_skips_version_decline',
        'scripts/mac_test/mac_test.py',
        Replacement(
            (
                '    if guest:\n'
                '        return "free"\n'
                '    if repository_name is not None and eligibility.linux_version_decline_path(paths.target, repository_name).exists():\n'
                '        return "bad"\n'
            ),
            (
                '    if repository_name is not None and eligibility.linux_version_decline_path(paths.target, repository_name).exists():\n'
                '        return "bad"\n'
                '    if guest:\n'
                '        return "free"\n'
            ),
        ),
    ),
    MoveSpec(
        'free_now', 34,
        'scripts.mac_test.test_step_one_faults.MacCapacityFaultTests.test_linux_decline_written_during_process_read_refuses_the_run',
        'scripts/mac_test/mac_test.py',
        CannotMove('The bad exit uses the repository mark result from this read.'),
        (
            'scripts.mac_test.test_step_one_faults.MacCapacityFaultTests.test_linux_capacity_uses_the_accepted_registry_entry',
            'scripts.mac_test.test_step_one_faults.MacCapacityFaultTests.test_registered_mac_capacity_uses_the_accepted_registry_entry',
        ),
    ),
    MoveSpec(
        'Hana read_evidence', 3,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_refused_route_precedes_controller_and_target_state',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '    if isinstance(policy, HanaStepRefused):\n'
                "        return placement.FreshHostEvidence(key, now, '', placement.FixedExclusion(policy.reason))\n"
                '    step = classify_step(request.profile, request.constraints)\n'
            ),
            (
                '    step = classify_step(request.profile, request.constraints)\n'
                '    if isinstance(policy, HanaStepRefused):\n'
                "        return placement.FreshHostEvidence(key, now, '', placement.FixedExclusion(policy.reason))\n"
            ),
        ),
    ),
    MoveSpec(
        'Hana read_evidence', 4,
        'scripts.aws_target.test_step_one_faults.HanaEvidenceFaultTests.test_refused_hana_command_skips_the_held_claim_lock',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '    if isinstance(step, HanaStepRefused):\n'
                "        return placement.FreshHostEvidence(key, now, '', placement.FixedExclusion('command'))\n"
                '    controller = controller_for(transport, read_only=True)\n'
            ),
            (
                '    controller = controller_for(transport, read_only=True)\n'
                '    if isinstance(step, HanaStepRefused):\n'
                "        return placement.FreshHostEvidence(key, now, '', placement.FixedExclusion('command'))\n"
            ),
        ),
    ),
    MoveSpec(
        'Hana read_evidence', 5,
        'scripts.aws_target.test_hana_placement.HanaControllerReadingTests.test_controller_paths_resolve_before_the_claim_directory_exists',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '    controller = controller_for(transport, read_only=True)\n'
                '    paths = claim_state.state_paths(target_name)\n'
            ),
            (
                '    paths = claim_state.state_paths(target_name)\n'
                '    controller = controller_for(transport, read_only=True)\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana read_evidence', 7,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_claim_directory_and_lock_exist_before_the_lifecycle_read',
        'scripts/mac_test/claim_state.py',
        CannotMove('The lock needs the descriptor opened in this step.'),
    ),
    MoveSpec(
        'Hana read_evidence', 8,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_lifecycle_inspection_runs_under_the_target_lock',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '    with claim_state.locked(paths.lock):\n'
                '        blocked = not isinstance(mac_test.blocking_claim_block(paths, key.session), mac_test.NoMacBlock)\n'
            ),
            (
                '    blocked = not isinstance(mac_test.blocking_claim_block(paths, key.session), mac_test.NoMacBlock)\n'
                '    with claim_state.locked(paths.lock):\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana read_evidence', 12,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_saved_replacement_precedes_the_settlement_controller_lock',
        'scripts/aws_target/hana_box.py',
        Replacement(
            (
                '                if access is file_lock.LockResult.BUSY or hana_replacement_record.held(self.directory):\n'
                '                    return HanaResourcesHeld()\n'
                '                return self.read_saved_lifecycle()\n'
            ),
            (
                '                lifecycle = self.read_saved_lifecycle()\n'
                '                if access is file_lock.LockResult.BUSY or hana_replacement_record.held(self.directory):\n'
                '                    return HanaResourcesHeld()\n'
                '                return lifecycle\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana read_evidence', 23,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_attached_claim_reads_unpublished_evidence_before_attempt_lock',
        'scripts/aws_target/hana_placement_adapter.py',
        CannotMove('The settlement helper must qualify the exact dispatch before it locks the attempt.'),
    ),
    MoveSpec(
        'Hana read_evidence', 29,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_reading_relocks_the_controller_for_attached_release',
        'scripts/aws_target/hana_box.py',
        Replacement(
            (
                '        with control_lock(self.directory):\n'
                '            from importlib import import_module\n'
                '\n'
                "            module = import_module('scripts.aws_target.hana_execution')\n"
                '            execution_guard_path = cast(Callable[[Path, str], Path], module.execution_guard_path)\n'
                '            execution_command_settled = cast(Callable[[Path, str], bool], module.execution_command_settled)\n'
                '\n'
                '            guarded = execution_guard_path(self.directory, execution).exists()\n'
            ),
            (
                '        from importlib import import_module\n'
                '\n'
                "        module = import_module('scripts.aws_target.hana_execution')\n"
                '        execution_guard_path = cast(Callable[[Path, str], Path], module.execution_guard_path)\n'
                '        execution_command_settled = cast(Callable[[Path, str], bool], module.execution_command_settled)\n'
                '\n'
                '        guarded = execution_guard_path(self.directory, execution).exists()\n'
                '        with control_lock(self.directory):\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana read_evidence', 30,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_attached_release_rechecks_the_journal_before_saving',
        'scripts/aws_target/hana_box.py',
        Replacement(
            (
                '            if guarded and not execution_command_settled(self.directory, execution):\n'
                "                return HanaClaimReleaseRefused('The Hana command settlement is unconfirmed')\n"
                '            row = self._read()\n'
                '            if isinstance(row, NoDeployment):\n'
                "                return HanaClaimReleaseRefused('No Hana deployment is available for release')\n"
                '            if row.claims and row.claims[0].execution != execution:\n'
                "                return HanaClaimReleaseRefused('The Hana lifecycle claim belongs to another execution')\n"
                '            if not guarded and not row.claims:\n'
                "                return HanaClaimReleaseRefused('The Hana lifecycle claim is missing')\n"
                '            blocked = lifecycle_release_block(row.state, row.operation)\n'
                '            if isinstance(blocked, HanaClaimReleaseRefused):\n'
                '                return blocked\n'
                '            if row.claims:\n'
                '                row.claims = []\n'
                '                row.delivered = NoDeliveredPermit()\n'
                '                row.idle_since = int(self.clock())\n'
                '                self._save(row)\n'
            ),
            (
                '            row = self._read()\n'
                '            if isinstance(row, NoDeployment):\n'
                "                return HanaClaimReleaseRefused('No Hana deployment is available for release')\n"
                '            if row.claims and row.claims[0].execution != execution:\n'
                "                return HanaClaimReleaseRefused('The Hana lifecycle claim belongs to another execution')\n"
                '            if not guarded and not row.claims:\n'
                "                return HanaClaimReleaseRefused('The Hana lifecycle claim is missing')\n"
                '            blocked = lifecycle_release_block(row.state, row.operation)\n'
                '            if isinstance(blocked, HanaClaimReleaseRefused):\n'
                '                return blocked\n'
                '            if row.claims:\n'
                '                row.claims = []\n'
                '                row.delivered = NoDeliveredPermit()\n'
                '                row.idle_since = int(self.clock())\n'
                '                self._save(row)\n'
                '            if guarded and not execution_command_settled(self.directory, execution):\n'
                "                return HanaClaimReleaseRefused('The Hana command settlement is unconfirmed')\n"
            ),
        ),
    ),
    MoveSpec(
        'Hana read_evidence', 31,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_attached_release_saves_idle_state_before_refresh',
        'scripts/aws_target/hana_box.py',
        CannotMove('The target claim deletion uses the success result of the lifecycle save.'),
    ),
    MoveSpec(
        'Hana read_evidence', 36,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_failed_refresh_after_attached_release_skips_spending',
        'scripts/aws_target/hana_placement_adapter.py',
        CannotMove('The resource hold exit follows the claim scan. The refresh can return earlier on the current claim.'),
    ),
    MoveSpec(
        'Hana read_evidence', 38,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_foreign_lifecycle_claim_keeps_diagnostic_and_skips_preview',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                "        current = any(claim.execution == record['claim_id'] for claim in snapshot.claims)\n"
                "        if (not current or record.get('cleanup_pending') or not generation\n"
                "                or record.get('instance_generation') != generation or 'remote_host' not in record):\n"
                "            cleanup.append(placement.RetainedCleanupClaim(reference, 'Hana startup or execution settlement remains pending'))\n"
                '        else:\n'
                '            adopted.append(placement.AdoptedProviderClaim(reference,\n'
                "                placement.ClaimHolderIdentity(store.host_name(), record['pid'], record['proc_start']), session,\n"
                '                transport.host, generation))\n'
                '        executions.append((reference, read_claim_execution(controller.directory, reference)))\n'
            ),
            (
                '        executions.append((reference, read_claim_execution(controller.directory, reference)))\n'
                "        current = any(claim.execution == record['claim_id'] for claim in snapshot.claims)\n"
                "        if (not current or record.get('cleanup_pending') or not generation\n"
                "                or record.get('instance_generation') != generation or 'remote_host' not in record):\n"
                "            cleanup.append(placement.RetainedCleanupClaim(reference, 'Hana startup or execution settlement remains pending'))\n"
                '        else:\n'
                '            adopted.append(placement.AdoptedProviderClaim(reference,\n'
                "                placement.ClaimHolderIdentity(store.host_name(), record['pid'], record['proc_start']), session,\n"
                '                transport.host, generation))\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana read_evidence', 39,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_execution_read_runs_after_the_target_lock_releases',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '        executions.append((reference, read_claim_execution(controller.directory, reference)))\n'
                "    if any(not any(row.record['claim_id'] == claim.execution for row in held) for claim in snapshot.claims):\n"
                "        return placement.HostEvidenceUnavailable(key, snapshot.observed_at, 'A lifecycle claim has no readable target claim')\n"
            ),
            (
                "    if any(not any(row.record['claim_id'] == claim.execution for row in held) for claim in snapshot.claims):\n"
                "        return placement.HostEvidenceUnavailable(key, snapshot.observed_at, 'A lifecycle claim has no readable target claim')\n"
                '    for held_claim in held:\n'
                '        record = held_claim.record\n'
                "        reference = placement.ProviderClaimReference('ssh', target_name, held_claim.scope,\n"
                "            record['claim_id'], record['episode'], record['attempt'])\n"
                '        executions.append((reference, read_claim_execution(controller.directory, reference)))\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana read_evidence', 40,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_unmatched_lifecycle_claim_refuses_before_spending_preview',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                "    if any(not any(row.record['claim_id'] == claim.execution for row in held) for claim in snapshot.claims):\n"
                "        return placement.HostEvidenceUnavailable(key, snapshot.observed_at, 'A lifecycle claim has no readable target claim')\n"
                '    eligibility: placement.HostEligibility = placement.AllowedHost()\n'
                '    if not controller.image_is_current(snapshot.deployment, workload=workload):\n'
            ),
            (
                '    image_is_current = controller.image_is_current(snapshot.deployment, workload=workload)\n'
                "    if any(not any(row.record['claim_id'] == claim.execution for row in held) for claim in snapshot.claims):\n"
                "        return placement.HostEvidenceUnavailable(key, snapshot.observed_at, 'A lifecycle claim has no readable target claim')\n"
                '    eligibility: placement.HostEligibility = placement.AllowedHost()\n'
                '    if not image_is_current:\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana read_evidence', 43,
        'scripts.aws_target.test_step_one_faults.HanaEvidenceFaultTests.test_blocked_stopped_hana_skips_the_spending_preview',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '    eligibility: placement.HostEligibility = placement.AllowedHost()\n'
                '    if not controller.image_is_current(snapshot.deployment, workload=workload):\n'
                '        eligibility = placement.FixedExclusion(placement.HANA_IMAGE_STALE)\n'
                '    elif blocked:\n'
                "        eligibility = placement.TemporaryExclusion('blocked')\n"
                '    elif (held or snapshot.claims) and not own_claim:\n'
                "        eligibility = placement.TemporaryExclusion('busy')\n"
                '    elif snapshot.state == box.Lifecycle.STARTING:\n'
                "        eligibility = placement.TemporaryExclusion('starting')\n"
                '    elif snapshot.state not in (box.Lifecycle.IDLE_STOPPED, box.Lifecycle.READY):\n'
                "        eligibility = placement.TemporaryExclusion('recovery')\n"
                '    elif isinstance(snapshot.operation, box.PendingOperation) and snapshot.operation.action == box.Action.STOP:\n'
                "        eligibility = placement.TemporaryExclusion('recovery')\n"
                '    elif snapshot.state == box.Lifecycle.READY and not generation:\n'
                "        eligibility = placement.TemporaryExclusion('starting')\n"
                '    elif snapshot.state == box.Lifecycle.IDLE_STOPPED:\n'
                '        preview = hana_spend.preview_placement_start(ledger.CostLedger(controller.directory),\n'
                '            controller.settings_path, workload, controller.path)\n'
                '        if isinstance(preview, hana_spend.PermitRefused):\n'
                '            eligibility = placement.TemporaryExclusion(preview.reason)\n'
            ),
            (
                '    eligibility: placement.HostEligibility = placement.AllowedHost()\n'
                '    image_is_current = controller.image_is_current(snapshot.deployment, workload=workload)\n'
                '    preview = (hana_spend.preview_placement_start(ledger.CostLedger(controller.directory),\n'
                '        controller.settings_path, workload, controller.path)\n'
                '        if image_is_current and snapshot.state == box.Lifecycle.IDLE_STOPPED else None)\n'
                '    if not image_is_current:\n'
                '        eligibility = placement.FixedExclusion(placement.HANA_IMAGE_STALE)\n'
                '    elif blocked:\n'
                "        eligibility = placement.TemporaryExclusion('blocked')\n"
                '    elif (held or snapshot.claims) and not own_claim:\n'
                "        eligibility = placement.TemporaryExclusion('busy')\n"
                '    elif snapshot.state == box.Lifecycle.STARTING:\n'
                "        eligibility = placement.TemporaryExclusion('starting')\n"
                '    elif snapshot.state not in (box.Lifecycle.IDLE_STOPPED, box.Lifecycle.READY):\n'
                "        eligibility = placement.TemporaryExclusion('recovery')\n"
                '    elif isinstance(snapshot.operation, box.PendingOperation) and snapshot.operation.action == box.Action.STOP:\n'
                "        eligibility = placement.TemporaryExclusion('recovery')\n"
                '    elif snapshot.state == box.Lifecycle.READY and not generation:\n'
                "        eligibility = placement.TemporaryExclusion('starting')\n"
                '    elif isinstance(preview, hana_spend.PermitRefused):\n'
                '        eligibility = placement.TemporaryExclusion(preview.reason)\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana read_evidence', 44,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_starting_lifecycle_precedes_spending_preview',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '    eligibility: placement.HostEligibility = placement.AllowedHost()\n'
                '    if not controller.image_is_current(snapshot.deployment, workload=workload):\n'
                '        eligibility = placement.FixedExclusion(placement.HANA_IMAGE_STALE)\n'
                '    elif blocked:\n'
                "        eligibility = placement.TemporaryExclusion('blocked')\n"
                '    elif (held or snapshot.claims) and not own_claim:\n'
                "        eligibility = placement.TemporaryExclusion('busy')\n"
                '    elif snapshot.state == box.Lifecycle.STARTING:\n'
                "        eligibility = placement.TemporaryExclusion('starting')\n"
                '    elif snapshot.state not in (box.Lifecycle.IDLE_STOPPED, box.Lifecycle.READY):\n'
                "        eligibility = placement.TemporaryExclusion('recovery')\n"
                '    elif isinstance(snapshot.operation, box.PendingOperation) and snapshot.operation.action == box.Action.STOP:\n'
                "        eligibility = placement.TemporaryExclusion('recovery')\n"
                '    elif snapshot.state == box.Lifecycle.READY and not generation:\n'
                "        eligibility = placement.TemporaryExclusion('starting')\n"
                '    elif snapshot.state == box.Lifecycle.IDLE_STOPPED:\n'
                '        preview = hana_spend.preview_placement_start(ledger.CostLedger(controller.directory),\n'
                '            controller.settings_path, workload, controller.path)\n'
                '        if isinstance(preview, hana_spend.PermitRefused):\n'
                '            eligibility = placement.TemporaryExclusion(preview.reason)\n'
            ),
            (
                '    eligibility: placement.HostEligibility = placement.AllowedHost()\n'
                '    if not controller.image_is_current(snapshot.deployment, workload=workload):\n'
                '        eligibility = placement.FixedExclusion(placement.HANA_IMAGE_STALE)\n'
                '    elif blocked:\n'
                "        eligibility = placement.TemporaryExclusion('blocked')\n"
                '    elif (held or snapshot.claims) and not own_claim:\n'
                "        eligibility = placement.TemporaryExclusion('busy')\n"
                '    else:\n'
                '        preview = (hana_spend.preview_placement_start(ledger.CostLedger(controller.directory),\n'
                '            controller.settings_path, workload, controller.path)\n'
                '            if snapshot.state in (box.Lifecycle.IDLE_STOPPED, box.Lifecycle.STARTING) else None)\n'
                '        if snapshot.state == box.Lifecycle.STARTING:\n'
                "            eligibility = placement.TemporaryExclusion('starting')\n"
                '        elif snapshot.state not in (box.Lifecycle.IDLE_STOPPED, box.Lifecycle.READY):\n'
                "            eligibility = placement.TemporaryExclusion('recovery')\n"
                '        elif isinstance(snapshot.operation, box.PendingOperation) and snapshot.operation.action == box.Action.STOP:\n'
                "            eligibility = placement.TemporaryExclusion('recovery')\n"
                '        elif snapshot.state == box.Lifecycle.READY and not generation:\n'
                "            eligibility = placement.TemporaryExclusion('starting')\n"
                '        elif isinstance(preview, hana_spend.PermitRefused):\n'
                '            eligibility = placement.TemporaryExclusion(preview.reason)\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana read_evidence', 48,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_invalid_preview_time_precedes_the_ledger_lock',
        'scripts/aws_target/hana_spend.py',
        Replacement(
            (
                '        if not self.settings.enabled:\n'
                "            return PermitRefused('Hana is disabled')\n"
                '        if type(now) is not int or type(expires) is not int or now < 0 or not 0 < expires - now <= self.settings.permit_max_seconds:\n'
                "            return PermitRefused('The permit deadline is outside its renewal window')\n"
                '        with self.book.locked_snapshot() as state:\n'
            ),
            (
                '        with self.book.locked_snapshot() as state:\n'
                '            if not self.settings.enabled:\n'
                "                return PermitRefused('Hana is disabled')\n"
                '            if type(now) is not int or type(expires) is not int or now < 0 or not 0 < expires - now <= self.settings.permit_max_seconds:\n'
                "                return PermitRefused('The permit deadline is outside its renewal window')\n"
            ),
        ),
    ),
    MoveSpec(
        'Hana read_evidence', 52,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_preview_restamps_inputs_after_pricing_before_reusing_result',
        'scripts/aws_target/hana_spend.py',
        CannotMove('The caller needs the preview result after its final input check.'),
    ),
    MoveSpec(
        'GPU gpu_step', 2,
        'scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_gpu_step_refuses_a_foreign_repository_before_selection',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                "    if repository != settings.text('hana_gpu_repository'):\n"
                "        return placement.FixedExclusion('This target requires the Hana repository')\n"
                "    selections = tuple(item.partition(':') for item in settings.words('hana_gpu_selections'))\n"
                '    targets = tuple(test for member, separator, test in selections if separator and member == package and test)\n'
            ),
            (
                "    selections = tuple(item.partition(':') for item in settings.words('hana_gpu_selections'))\n"
                '    targets = tuple(test for member, separator, test in selections if separator and member == package and test)\n'
                "    if repository != settings.text('hana_gpu_repository'):\n"
                "        return placement.FixedExclusion('This target requires the Hana repository')\n"
            ),
        ),
    ),
    MoveSpec(
        'GPU gpu_step', 3,
        'scripts.aws_target.test_step_one_faults.GpuEvidenceFaultTests.test_invalid_gpu_selections_preserve_a_dead_owners_claim',
        'scripts/aws_target/hana_placement_adapter.py',
        CannotMove('The package and command check needs the configured test selection.'),
    ),
    MoveSpec(
        'GPU gpu_step', 5,
        'scripts.aws_target.test_step_one_faults.GpuEvidenceFaultTests.test_invalid_gpu_selections_preserve_a_dead_owners_claim',
        'scripts/aws_target/hana_placement_adapter.py',
        CannotMove('This path returns the setup result. There is no next step.'),
    ),
    MoveSpec(
        'GPU gpu_setup', 2,
        'scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_gpu_setup_checks_the_switch_before_saved_grants',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '    switch = aws_switch(settings)\n'
                '    if not isinstance(switch, AwsOn):\n'
                '        return HanaStepRefused(cloud_gate_off_reason(switch))\n'
                '    try:\n'
                "        if settings.text('hana_gpu_route_enabled') != 'on':\n"
                '            return HanaStepRefused(GPU_SETUP_REQUIRED)\n'
            ),
            (
                '    switch = aws_switch(settings)\n'
                '    try:\n'
                "        enabled = settings.text('hana_gpu_route_enabled') == 'on'\n"
                '        if not isinstance(switch, AwsOn):\n'
                '            return HanaStepRefused(cloud_gate_off_reason(switch))\n'
                '        if not enabled:\n'
                '            return HanaStepRefused(GPU_SETUP_REQUIRED)\n'
            ),
        ),
    ),
    MoveSpec(
        'GPU read_gpu_evidence', 1,
        'scripts.aws_target.test_step_one_faults.GpuEvidenceFaultTests.test_invalid_gpu_selections_preserve_a_dead_owners_claim',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '    destination = key.destination\n'
                '    repo = eligibility.repository_identity(Path(request.constraints.repository))\n'
                "    policy = gpu_step(transport, repo.key if isinstance(repo, eligibility.KnownRepository) else '',\n"
                "                      key.package, key.command_kind if isinstance(key.command_kind, str) else '', key.command, configuration=configuration)\n"
                '    if not key.command:\n'
                '        policy = placement.FixedExclusion(GPU_SELECTION_REQUIRED)\n'
            ),
            (
                '    destination = key.destination\n'
                '    empty_command = not key.command\n'
                '    empty_policy = placement.FixedExclusion(GPU_SELECTION_REQUIRED) if empty_command else None\n'
                '    repo = eligibility.repository_identity(Path(request.constraints.repository))\n'
                "    policy = gpu_step(transport, repo.key if isinstance(repo, eligibility.KnownRepository) else '',\n"
                "                      key.package, key.command_kind if isinstance(key.command_kind, str) else '', key.command, configuration=configuration)\n"
                '    if empty_policy is not None:\n'
                '        policy = empty_policy\n'
            ),
        ),
    ),
    MoveSpec(
        'GPU read_gpu_evidence', 2,
        'scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_empty_gpu_command_is_fixed_before_the_claim_scan',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '    if not key.command:\n'
                '        policy = placement.FixedExclusion(GPU_SELECTION_REQUIRED)\n'
                '    if (not isinstance(request.constraints.selection, placement.PinnedHost)\n'
                '            or request.constraints.selection.target != destination.target):\n'
                "        policy = placement.FixedExclusion('This target requires --target hana-gpu')\n"
            ),
            (
                "    pin_refusal = (placement.FixedExclusion('This target requires --target hana-gpu')\n"
                '        if (not isinstance(request.constraints.selection, placement.PinnedHost)\n'
                '            or request.constraints.selection.target != destination.target) else None)\n'
                '    if not key.command:\n'
                '        policy = placement.FixedExclusion(GPU_SELECTION_REQUIRED)\n'
                '    if pin_refusal is not None:\n'
                '        policy = pin_refusal\n'
            ),
        ),
    ),
    MoveSpec(
        'GPU read_gpu_evidence', 3,
        'scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_wrong_gpu_pin_is_fixed_before_the_claim_scan',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '    if (not isinstance(request.constraints.selection, placement.PinnedHost)\n'
                '            or request.constraints.selection.target != destination.target):\n'
                "        policy = placement.FixedExclusion('This target requires --target hana-gpu')\n"
                '    generation = gpu_command_generation(key.command)\n'
                '    paths = claim_state.state_paths(destination.target)\n'
            ),
            (
                '    generation = gpu_command_generation(key.command)\n'
                '    paths = claim_state.state_paths(destination.target)\n'
                '    if (not isinstance(request.constraints.selection, placement.PinnedHost)\n'
                '            or request.constraints.selection.target != destination.target):\n'
                "        policy = placement.FixedExclusion('This target requires --target hana-gpu')\n"
            ),
        ),
    ),
    MoveSpec(
        'GPU read_gpu_evidence', 5,
        'scripts.aws_target.test_step_one_faults.GpuEvidenceFaultTests.test_invalid_gpu_selections_preserve_a_dead_owners_claim',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '    with claim_state.locked(paths.lock):\n'
                '        for held in claim_state.read_claims(paths):\n'
            ),
            (
                '    claims = claim_state.read_claims(paths)\n'
                '    with claim_state.locked(paths.lock):\n'
                '        for held in claims:\n'
            ),
        ),
    ),
    MoveSpec(
        'GPU read_gpu_evidence', 13,
        'scripts.aws_target.test_step_one_faults.GpuEvidenceFaultTests.test_damaged_gpu_block_preserves_the_unpinned_refusal',
        'scripts/aws_target/hana_placement_adapter.py',
        CannotMove('The blocked exit needs the block result from this read.'),
    ),
    MoveSpec(
        'SSH dispatch', 4,
        'scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_ssh_gpu_routing_and_pin_refuse_before_repository_lookup',
        'scripts/build_targets/build_targets.py',
        Replacement(
            (
                '        if isinstance(routing, LocalRequired):\n'
                '            return ExcludedTarget(target, routing.reason)\n'
                '        if not isinstance(selection, Pinned) or selection.target != target.name:\n'
                "            return ExcludedTarget(target, 'This target requires --target hana-gpu')\n"
                '        identity = eligibility.repository_identity(repo_root)\n'
            ),
            (
                '        identity = eligibility.repository_identity(repo_root)\n'
                '        if isinstance(routing, LocalRequired):\n'
                '            return ExcludedTarget(target, routing.reason)\n'
                '        if not isinstance(selection, Pinned) or selection.target != target.name:\n'
                "            return ExcludedTarget(target, 'This target requires --target hana-gpu')\n"
            ),
        ),
    ),
    MoveSpec(
        'SSH dispatch', 5,
        'scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_ssh_gpu_uses_repository_identity_then_shares_the_settings',
        'scripts/build_targets/build_targets.py',
        CannotMove('The fixed or eligible reply needs the result of gpu_step.'),
    ),
    MoveSpec(
        'SSH dispatch', 6,
        'scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_ssh_gpu_returns_fixed_setup_refusal_without_lifecycle_inspection',
        'scripts/build_targets/build_targets.py',
        CannotMove('This GPU path returns its result before any Hana branch.'),
    ),
    MoveSpec(
        'SSH dispatch', 7,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_ssh_hana_local_requirement_precedes_route_and_lifecycle',
        'scripts/build_targets/build_targets.py',
        Replacement(
            (
                '        if isinstance(routing, LocalRequired):\n'
                '            return ExcludedTarget(target, routing.reason)\n'
                '        policy = hana_placement.fixed_policy(transport, str(repo_root), kind)\n'
            ),
            (
                '        policy = hana_placement.fixed_policy(transport, str(repo_root), kind)\n'
                '        if isinstance(routing, LocalRequired):\n'
                '            return ExcludedTarget(target, routing.reason)\n'
            ),
        ),
    ),
    MoveSpec(
        'SSH dispatch', 8,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_ssh_hana_policy_refusal_precedes_controller_construction',
        'scripts/build_targets/build_targets.py',
        Replacement(
            (
                '        if isinstance(policy, hana_placement.HanaStepRefused):\n'
                '            return ExcludedTarget(target, policy.reason)\n'
                '        controller = hana_placement.controller_for(transport, read_only=True)\n'
                '        snapshot = controller.inspect()\n'
            ),
            (
                '        controller = hana_placement.controller_for(transport, read_only=True)\n'
                '        snapshot = controller.inspect()\n'
                '        if isinstance(policy, hana_placement.HanaStepRefused):\n'
                '            return ExcludedTarget(target, policy.reason)\n'
            ),
        ),
    ),
    MoveSpec(
        'SSH dispatch', 9,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_ssh_hana_resource_lock_conflict_skips_lifecycle_read',
        'scripts/aws_target/hana_box.py',
        Replacement(
            (
                '            with hana_work_lock(self.directory) as access:\n'
                '                if access is file_lock.LockResult.BUSY or hana_replacement_record.held(self.directory):\n'
                '                    return HanaResourcesHeld()\n'
                '                return self.read_saved_lifecycle()\n'
            ),
            (
                '            lifecycle = self.read_saved_lifecycle()\n'
                '            with hana_work_lock(self.directory) as access:\n'
                '                if access is file_lock.LockResult.BUSY or hana_replacement_record.held(self.directory):\n'
                '                    return HanaResourcesHeld()\n'
                '                return lifecycle\n'
            ),
        ),
    ),
    MoveSpec(
        'SSH dispatch', 10,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_ssh_hana_unreadable_lifecycle_skips_image_check',
        'scripts/aws_target/hana_box.py',
        CannotMove('The refusal uses the lifecycle observation returned by this read.'),
    ),
    MoveSpec(
        'SSH dispatch', 12,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_ssh_hana_stale_image_precedes_the_busy_lifecycle_refusal',
        'scripts/build_targets/build_targets.py',
        Replacement(
            (
                '        from scripts.aws_target import hana_box\n'
                '        if not controller.image_is_current(snapshot.deployment):\n'
                '            return ExcludedTarget(target, hana_box.HANA_IMAGE_STALE)\n'
                '        if snapshot.claims:\n'
                "            return ExcludedTarget(target, 'busy')\n"
            ),
            (
                '        from scripts.aws_target import hana_box\n'
                '        busy = bool(snapshot.claims)\n'
                '        if not controller.image_is_current(snapshot.deployment):\n'
                '            return ExcludedTarget(target, hana_box.HANA_IMAGE_STALE)\n'
                '        if busy:\n'
                "            return ExcludedTarget(target, 'busy')\n"
            ),
        ),
    ),
    MoveSpec(
        'SSH dispatch', 13,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_ssh_hana_reports_busy_after_checking_the_current_image',
        'scripts/build_targets/build_targets.py',
        CannotMove('The Hana result returns on this path. The next row applies to ordinary SSH.'),
    ),
    MoveSpec(
        'Linux target eligibility', 2,
        'scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_guest_execution_settings_refuse_before_transport_read',
        'scripts/build_targets/build_targets.py',
        Replacement(
            (
                '    if target.name == eligibility.MAC_LINUX_TARGET:\n'
                "        return ExcludedTarget(target, 'The Mac Linux guest requires an exact queue assignment')\n"
                '    if isinstance(hana_placement.read_execution_transport(target), (hana_placement.HanaControlTransport, HanaGpuNextestTransport)):\n'
                "        return ExcludedTarget(target, 'Hana requires an exact queue assignment')\n"
            ),
            (
                '    transport = hana_placement.read_execution_transport(target)\n'
                '    if target.name == eligibility.MAC_LINUX_TARGET:\n'
                "        return ExcludedTarget(target, 'The Mac Linux guest requires an exact queue assignment')\n"
                '    if isinstance(transport, (hana_placement.HanaControlTransport, HanaGpuNextestTransport)):\n'
                "        return ExcludedTarget(target, 'Hana requires an exact queue assignment')\n"
            ),
        ),
    ),
    MoveSpec(
        'Linux target eligibility', 3,
        'scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_linux_transport_is_read_again_before_execution_settings',
        'scripts/build_targets/build_targets.py',
        CannotMove('The remote policy uses the execution settings that this step returns.'),
    ),
    MoveSpec(
        'macOS target eligibility', 3,
        'scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_ssh_dispatch_reads_mac_capacity_before_delegating',
        'scripts/build_targets/build_targets.py',
        CannotMove('The Linux refusal and the native Mac delegate are on different paths.'),
    ),
    MoveSpec(
        'macOS target eligibility', 4,
        'scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_mac_local_requirement_resolves_session_before_returning',
        'scripts/build_targets/build_targets.py',
        Replacement(
            (
                '    session = claim_state.submitting_session(session)\n'
                '    if isinstance(routing, LocalRequired):\n'
                '        return ExcludedTarget(target, routing.reason)\n'
                '    try:\n'
                '        name = target.name if isinstance(target, SshTarget) else "mac"\n'
                '        backoff = eligibility.NO_BACKOFF if recover_mac_backoff else eligibility.READ_BACKOFF\n'
                '        repository = step_policy(target, repo_root, package, kind, backoff=backoff, configuration=configuration)\n'
                '        if isinstance(repository, ExcludedTarget):\n'
                '            return repository\n'
            ),
            (
                '    if isinstance(routing, LocalRequired):\n'
                '        return ExcludedTarget(target, routing.reason)\n'
                '    try:\n'
                '        name = target.name if isinstance(target, SshTarget) else "mac"\n'
                '        backoff = eligibility.NO_BACKOFF if recover_mac_backoff else eligibility.READ_BACKOFF\n'
                '        repository = step_policy(target, repo_root, package, kind, backoff=backoff, configuration=configuration)\n'
                '        if isinstance(repository, ExcludedTarget):\n'
                '            return repository\n'
                '        session = claim_state.submitting_session(session)\n'
            ),
        ),
    ),
    MoveSpec(
        'macOS target eligibility', 8,
        'scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_unreadable_mac_settings_refuse_before_disk_recovery',
        'scripts/build_targets/build_targets.py',
        CannotMove('The state error returns through the exception path. The next step requires a capacity result.'),
    ),
    MoveSpec(
        'macOS target eligibility', 10,
        'scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_bad_mac_queries_disk_recovery_before_any_probe',
        'scripts/build_targets/build_targets.py',
        CannotMove('The decision to return disk recovery pending uses the recovery result from this step.'),
    ),
    MoveSpec(
        'macOS target eligibility', 12,
        'scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_mac_off_busy_and_unreadable_capacity_still_reach_the_probe',
        'scripts/build_targets/build_targets.py',
        CannotMove('The startup check needs the probe result.'),
    ),
    MoveSpec(
        'macOS target eligibility', 14,
        'scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_backoff_written_during_mac_probe_precedes_failure_publication',
        'scripts/build_targets/build_targets.py',
        Replacement(
            (
                '        if isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff):\n'
                '            return ExcludedTarget(target, "backoff")\n'
                '        if isinstance(probe, offload.UnavailableProbe):\n'
                '            delay = (config.unreachable_backoff_s if isinstance(config, eligibility.OffloadConfig)\n'
                '                     else config.configuration.number("unreachable_backoff_s"))\n'
                '            offload.write_backoff(time.time() + delay, name, wait=not recover_mac_backoff)\n'
                '            return ExcludedTarget(target, "unreachable")\n'
            ),
            (
                '        if isinstance(probe, offload.UnavailableProbe):\n'
                '            delay = (config.unreachable_backoff_s if isinstance(config, eligibility.OffloadConfig)\n'
                '                     else config.configuration.number("unreachable_backoff_s"))\n'
                '            offload.write_backoff(time.time() + delay, name, wait=not recover_mac_backoff)\n'
                '        if isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff):\n'
                '            return ExcludedTarget(target, "backoff")\n'
                '        if isinstance(probe, offload.UnavailableProbe):\n'
                '            return ExcludedTarget(target, "unreachable")\n'
            ),
        ),
    ),
    MoveSpec(
        'macOS target eligibility', 17,
        'scripts.build_targets.test_step_one_rows.StepOneRows.test_recovery_requests_follow_the_disk_read',
        'scripts/build_targets/build_targets.py',
        CannotMove('The decision uses the result of the recovery callback.'),
    ),
    MoveSpec(
        'macOS target eligibility', 18,
        'scripts.build_targets.test_step_one_rows.StepOneRows.test_disk_recovery_maps_active_ready_and_short',
        'scripts/build_targets/build_targets.py',
        CannotMove('The callback route returns before the branch that installs handlers.'),
    ),
    MoveSpec(
        'macOS target eligibility', 21,
        'scripts.build_targets.test_step_one_rows.StepOneRows.test_mac_probe_maps_interruption_and_read_errors',
        'scripts/build_targets/build_targets.py',
        CannotMove('The signal and error paths return here. There is no next step.'),
    ),
    MoveSpec(
        'Shared SSH step policy', 9,
        'scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_workspace_policy_follows_workspace_paths_and_skips_excluded_members',
        'scripts/mac_test/eligibility.py',
        CannotMove('The repository decision uses the results of the manifest and dependency reads.'),
    ),
    MoveSpec(
        'offload.probe_mac', 1,
        'scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_probe_resolves_target_before_taking_its_start_stamp',
        'scripts/mac_test/offload.py',
        CannotMove('The Linux settings guard uses the layout selected by this target read.'),
    ),
    MoveSpec(
        'offload.probe_mac', 2,
        'scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_linux_probe_requires_execution_settings_before_ssh_and_fence',
        'scripts/mac_test/offload.py',
        CannotMove('The Linux probe command uses execution settings that the guard checks.'),
    ),
    MoveSpec(
        'offload.probe_mac', 5,
        'scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_mac_probe_resolves_mirror_before_writing_start_fence',
        'scripts/mac_test/offload.py',
        CannotMove('The fence command uses the selected timeout and appends to the mirror command built in this step.'),
    ),
    MoveSpec(
        'offload.probe_mac', 6,
        'scripts.mac_test.test_step_one_rows.StepOneRows.test_mac_probe_saves_exact_start_fence_before_ssh',
        'scripts/mac_test/offload.py',
        Replacement(
            (
                '    identity = controller.claim_identity\n'
                '    watch_root = offload_mirror_root.get() if not linux else None\n'
                '    if isinstance(identity, claim_state.ClaimIdentity):\n'
                '        path = pending_start_path(target, identity, scope_key=controller.claim_scope_key)\n'
                '        path.parent.mkdir(parents=True, exist_ok=True)\n'
                '        write_text_atomic(path, pending_start_key(identity))\n'
                '        prepare = prepare_start_fence_command(identity, target, scope_key=controller.claim_scope_key,\n'
                '                                              machine_id_timeout=timeout_s if watch_root is not None else None)\n'
                '        script = ("(\\n" + script + "\\n)\\nprobe_status=$?\\n"\n'
                '                  + "if [ \\"$probe_status\\" -eq 0 ]; then\\n"\n'
                '                  + prepare + " || exit 1\\nfi\\n"\n'
                '                  + \'exit "$probe_status"\')\n'
                '    result = controller.capture(\n'
                '        [*ssh_prefix(config), script],\n'
                '        CommandTimeLimit(timeout_s),\n'
                '    )\n'
            ),
            (
                '    identity = controller.claim_identity\n'
                '    watch_root = offload_mirror_root.get() if not linux else None\n'
                '    if isinstance(identity, claim_state.ClaimIdentity):\n'
                '        prepare = prepare_start_fence_command(identity, target, scope_key=controller.claim_scope_key,\n'
                '                                              machine_id_timeout=timeout_s if watch_root is not None else None)\n'
                '        script = ("(\\n" + script + "\\n)\\nprobe_status=$?\\n"\n'
                '                  + "if [ \\"$probe_status\\" -eq 0 ]; then\\n"\n'
                '                  + prepare + " || exit 1\\nfi\\n"\n'
                '                  + \'exit "$probe_status"\')\n'
                '    result = controller.capture(\n'
                '        [*ssh_prefix(config), script],\n'
                '        CommandTimeLimit(timeout_s),\n'
                '    )\n'
                '    if isinstance(identity, claim_state.ClaimIdentity):\n'
                '        path = pending_start_path(target, identity, scope_key=controller.claim_scope_key)\n'
                '        path.parent.mkdir(parents=True, exist_ok=True)\n'
                '        write_text_atomic(path, pending_start_key(identity))\n'
            ),
        ),
    ),
    MoveSpec(
        'offload.probe_mac', 7,
        'scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_probe_uses_bounded_ssh_before_claim_state_lock',
        'scripts/mac_test/offload.py',
        CannotMove('The unresolved startup exit requires the SSH result.'),
    ),
    MoveSpec(
        'offload.probe_mac', 8,
        'scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_unresolved_linux_startup_does_not_publish_probe_failure',
        'scripts/mac_test/offload.py',
        Replacement(
            (
                '    if (linux and isinstance(result, CommandOutput)\n'
                '            and result.stdout.strip() == "linux_startup=unresolved"):\n'
                '        return UnresolvedSlotStartup()\n'
                '    if isinstance(result, CommandOutput) and result.status == 0:\n'
                '        probe = parse_probe(result.stdout)\n'
                '        if isinstance(probe, ProbeSnapshot):\n'
            ),
            (
                '    probe = parse_probe(result.stdout) if isinstance(result, CommandOutput) and result.status == 0 else None\n'
                '    if (linux and isinstance(result, CommandOutput)\n'
                '            and result.stdout.strip() == "linux_startup=unresolved"):\n'
                '        return UnresolvedSlotStartup()\n'
                '    if isinstance(result, CommandOutput) and result.status == 0:\n'
                '        if isinstance(probe, ProbeSnapshot):\n'
            ),
        ),
    ),
    MoveSpec(
        'offload.probe_mac', 10,
        'scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_mac_probe_locks_claim_state_after_transport_for_watch_origin',
        'scripts/mac_test/offload.py',
        Replacement(
            (
                '    with claim_state.locked(paths.lock):\n'
                '        record = claim_state.read_run(path)\n'
            ),
            (
                '    record = claim_state.read_run(path)\n'
                '    with claim_state.locked(paths.lock):\n'
            ),
        ),
    ),
    MoveSpec(
        'offload.probe_mac', 11,
        'scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_mac_probe_rereads_changed_claim_before_watch_publication',
        'scripts/mac_test/offload.py',
        Replacement(
            (
                '        record = claim_state.read_run(path)\n'
                '        if (isinstance(record, claim_state.NoRun) or "remote_host" not in record\n'
                '                or record["remote_host"] != host or record["pid"] != os.getpid()\n'
                '                or claim_state.claim_identity(record) != identity\n'
                '                or record.get("mac_repository") != repository.record()\n'
                '                or record.get("mac_watch_origin") == origin):\n'
                '            return\n'
                '        if origin is None:\n'
                '            _ = record.pop("mac_watch_origin", None)\n'
                '        else:\n'
                '            record["mac_watch_origin"] = origin\n'
                '        write_text_atomic(path, json.dumps(record, separators=(",", ":")) + "\\n")\n'
            ),
            (
                '        record = claim_state.read_run(path)\n'
                '        if isinstance(record, claim_state.NoRun) or "remote_host" not in record:\n'
                '            return\n'
                '        matches = (record["remote_host"] == host and record["pid"] == os.getpid()\n'
                '                   and claim_state.claim_identity(record) == identity\n'
                '                   and record.get("mac_repository") == repository.record()\n'
                '                   and record.get("mac_watch_origin") != origin)\n'
                '        if origin is None:\n'
                '            _ = record.pop("mac_watch_origin", None)\n'
                '        else:\n'
                '            record["mac_watch_origin"] = origin\n'
                '        write_text_atomic(path, json.dumps(record, separators=(",", ":")) + "\\n")\n'
                '        if not matches:\n'
                '            return\n'
            ),
        ),
    ),
    MoveSpec(
        'offload.probe_mac', 12,
        'scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_mac_probe_saves_and_clears_the_exact_claims_watch_origin',
        'scripts/mac_test/offload.py',
        CannotMove('The probe caller completes this helper before it records reachability. Moving the write out of the helper would change its interface.'),
    ),
    MoveSpec(
        'Probe result and backoff helpers', 5,
        'scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_probe_failure_resolves_mark_path_after_ssh_before_lock',
        'scripts/mac_test/offload.py',
        CannotMove('The failure lock path uses the directory resolved in this row.'),
    ),
    MoveSpec(
        'Probe result and backoff helpers', 6,
        'scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_failed_probe_does_not_wait_for_the_result_lock',
        'scripts/mac_test/offload.py',
        Replacement(
            (
                '        with claim_state.locked(mark.parent / PROBE_RESULT_LOCK_NAME, wait=False):\n'
                '            changed = not mark.exists()\n'
            ),
            (
                '        changed = not mark.exists()\n'
                '        with claim_state.locked(mark.parent / PROBE_RESULT_LOCK_NAME, wait=False):\n'
            ),
        ),
    ),
    MoveSpec(
        'Probe result and backoff helpers', 9,
        'scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_backoff_write_obeys_the_caller_lock_mode',
        'scripts/mac_test/offload.py',
        Replacement(
            (
                '        with claim_state.locked(path.parent / PROBE_RESULT_LOCK_NAME, wait=wait):\n'
                '            write_text_atomic(path, f"{until:.6f}\\n", new_file_mode=0o600)\n'
            ),
            (
                '        write_text_atomic(path, f"{until:.6f}\\n", new_file_mode=0o600)\n'
                '        with claim_state.locked(path.parent / PROBE_RESULT_LOCK_NAME, wait=wait):\n'
                '            pass\n'
            ),
        ),
    ),
    MoveSpec(
        'Mac disk sweep', 2,
        'scripts.mac_test.test_floor_sweep.FloorSweepTests.test_ready_disk_reading_skips_the_sweep_lock_file',
        'scripts/mac_test/offload.py',
        Replacement(
            (
                '    if isinstance(disk, MacDiskReady):\n'
                '        return disk\n'
                '    try:\n'
                '        directory = eligibility.state_directory()\n'
                '        directory.mkdir(parents=True, exist_ok=True)\n'
                '        # Keep the inode stable so every waiter uses the same lock.\n'
                '        path = directory / f"floor-sweep-{quote(config.host, safe=\'\')}.lock"\n'
                '        with path.open("a+") as lock:\n'
            ),
            (
                '    try:\n'
                '        directory = eligibility.state_directory()\n'
                '        directory.mkdir(parents=True, exist_ok=True)\n'
                '        # Keep the inode stable so every waiter uses the same lock.\n'
                '        path = directory / f"floor-sweep-{quote(config.host, safe=\'\')}.lock"\n'
                '        with path.open("a+") as lock:\n'
                '            if isinstance(disk, MacDiskReady):\n'
                '                return disk\n'
            ),
        ),
    ),
    MoveSpec(
        'Mac disk sweep', 3,
        'scripts.mac_test.test_floor_sweep.FloorSweepTests.test_sweep_creates_its_directory_and_file_before_locking',
        'scripts/mac_test/offload.py',
        CannotMove('The sweep lock needs the descriptor opened in this step.'),
    ),
    MoveSpec(
        'Mac disk sweep', 5,
        'scripts.mac_test.test_floor_sweep.FloorSweepTests.test_sweep_flushes_the_interrupted_marker_before_ssh',
        'scripts/mac_test/offload.py',
        Replacement(
            (
                '                _ = lock.seek(0)\n'
                '                _ = lock.truncate()\n'
                '                _ = lock.write("floor sweep was interrupted")\n'
                '                lock.flush()\n'
                '                if isinstance(config, OffloadConfig):\n'
                '                    settings = eligibility.config_path() if isinstance(config.source, DefaultMacSettings) else config.source\n'
                '                    timeout = conf.read(settings).number("floor_sweep_timeout_s")\n'
                '                else:\n'
                '                    timeout = config.configuration.number("floor_sweep_timeout_s")\n'
            ),
            (
                '                if isinstance(config, OffloadConfig):\n'
                '                    settings = eligibility.config_path() if isinstance(config.source, DefaultMacSettings) else config.source\n'
                '                    timeout = conf.read(settings).number("floor_sweep_timeout_s")\n'
                '                else:\n'
                '                    timeout = config.configuration.number("floor_sweep_timeout_s")\n'
                '                _ = lock.seek(0)\n'
                '                _ = lock.truncate()\n'
                '                _ = lock.write("floor sweep was interrupted")\n'
                '                lock.flush()\n'
            ),
        ),
    ),
    MoveSpec(
        'Mac disk sweep', 8,
        'scripts.mac_test.test_floor_sweep.FloorSweepTests.test_sweep_replaces_the_marker_before_the_final_disk_read',
        'scripts/mac_test/offload.py',
        Replacement(
            (
                '        with path.open("a+") as lock:\n'
                '            try:\n'
                '                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n'
                '            except BlockingIOError:\n'
                '                fcntl.flock(lock, fcntl.LOCK_EX)\n'
                '            else:\n'
                '                _ = lock.seek(0)\n'
                '                _ = lock.truncate()\n'
                '                _ = lock.write("floor sweep was interrupted")\n'
                '                lock.flush()\n'
                '                if isinstance(config, OffloadConfig):\n'
                '                    settings = eligibility.config_path() if isinstance(config.source, DefaultMacSettings) else config.source\n'
                '                    timeout = conf.read(settings).number("floor_sweep_timeout_s")\n'
                '                else:\n'
                '                    timeout = config.configuration.number("floor_sweep_timeout_s")\n'
                '                result = controller.capture(\n'
                '                    [*ssh_prefix(config),\n'
                '                     "~/.claude/scripts/lib/py ~/.claude/scripts/lint/sweep.py --floor-only --host mac"],\n'
                '                    CommandTimeLimit(timeout),\n'
                '                )\n'
                '                if isinstance(result, CommandTimedOut):\n'
                '                    cause = f"floor sweep timed out after {timeout:g} s"\n'
                '                elif isinstance(result, CommandCouldNotStart):\n'
                '                    cause = "floor sweep could not start"\n'
                '                elif result.status != 0:\n'
                '                    detail = " ".join(result.stderr.split())\n'
                '                    cause = f"floor sweep exited with status {result.status}" + (f": {detail}" if detail else "")\n'
                '                else:\n'
                '                    cause = "ok"\n'
                '                _ = lock.seek(0)\n'
                '                _ = lock.truncate()\n'
                '                _ = lock.write(cause)\n'
                '                lock.flush()\n'
                '            _ = lock.seek(0)\n'
                '            cause = lock.read()\n'
                '            after = probe_mac(controller, config, repository, target, slot)\n'
            ),
            (
                '        with path.open("a+") as lock:\n'
                '            try:\n'
                '                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n'
                '            except BlockingIOError:\n'
                '                fcntl.flock(lock, fcntl.LOCK_EX)\n'
                '                _ = lock.seek(0)\n'
                '                cause = lock.read()\n'
                '            else:\n'
                '                _ = lock.seek(0)\n'
                '                _ = lock.truncate()\n'
                '                _ = lock.write("floor sweep was interrupted")\n'
                '                lock.flush()\n'
                '                if isinstance(config, OffloadConfig):\n'
                '                    settings = eligibility.config_path() if isinstance(config.source, DefaultMacSettings) else config.source\n'
                '                    timeout = conf.read(settings).number("floor_sweep_timeout_s")\n'
                '                else:\n'
                '                    timeout = config.configuration.number("floor_sweep_timeout_s")\n'
                '                result = controller.capture(\n'
                '                    [*ssh_prefix(config),\n'
                '                     "~/.claude/scripts/lib/py ~/.claude/scripts/lint/sweep.py --floor-only --host mac"],\n'
                '                    CommandTimeLimit(timeout),\n'
                '                )\n'
                '                if isinstance(result, CommandTimedOut):\n'
                '                    cause = f"floor sweep timed out after {timeout:g} s"\n'
                '                elif isinstance(result, CommandCouldNotStart):\n'
                '                    cause = "floor sweep could not start"\n'
                '                elif result.status != 0:\n'
                '                    detail = " ".join(result.stderr.split())\n'
                '                    cause = f"floor sweep exited with status {result.status}" + (f": {detail}" if detail else "")\n'
                '                else:\n'
                '                    cause = "ok"\n'
                '                _ = lock.seek(0)\n'
                '                earlier = lock.read()\n'
                '                _ = lock.seek(0)\n'
                '                _ = lock.truncate()\n'
                '                _ = lock.write(cause)\n'
                '                lock.flush()\n'
                '                cause = earlier\n'
                '            after = probe_mac(controller, config, repository, target, slot)\n'
            ),
        ),
    ),
    MoveSpec(
        'Probe recovery start and worker', 6,
        'scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_recovery_returns_before_claim_when_registration_excludes_transport',
        'scripts/build_targets/build_targets.py',
        Replacement(
            (
                '        config = ssh_target_config(target)\n'
                '        if isinstance(config, ExcludedTarget):\n'
                '            return 0\n'
                '        mac_repository: claim_state.MacRepositoryIdentity | claim_state.WholeMacScope = claim_state.WHOLE_MAC\n'
                '        if target.platform == "macos":\n'
                '            mirror = claim_state.mac_repository_identity(args.repo_root)\n'
                '            if isinstance(mirror, claim_state.WholeMacScope):\n'
                '                return 0\n'
                '            saved = mirror.claim_repository()\n'
                '            if not isinstance(saved, claim_state.MacRepositoryIdentity):\n'
                '                return 0\n'
                '            mac_repository = saved\n'
                '            repository = eligibility.KnownRepository(mac_repository.mirror_name, mac_repository.key)\n'
                '        else:\n'
                '            repository = eligibility.repository_identity(Path(args.repo_root))\n'
                '        if isinstance(repository, eligibility.UnknownRepository):\n'
                '            return 0\n'
            ),
            (
                '        mac_repository: claim_state.MacRepositoryIdentity | claim_state.WholeMacScope = claim_state.WHOLE_MAC\n'
                '        if target.platform == "macos":\n'
                '            mirror = claim_state.mac_repository_identity(args.repo_root)\n'
                '            if isinstance(mirror, claim_state.WholeMacScope):\n'
                '                return 0\n'
                '            saved = mirror.claim_repository()\n'
                '            if not isinstance(saved, claim_state.MacRepositoryIdentity):\n'
                '                return 0\n'
                '            mac_repository = saved\n'
                '            repository = eligibility.KnownRepository(mac_repository.mirror_name, mac_repository.key)\n'
                '        else:\n'
                '            repository = eligibility.repository_identity(Path(args.repo_root))\n'
                '        if isinstance(repository, eligibility.UnknownRepository):\n'
                '            return 0\n'
                '        config = ssh_target_config(target)\n'
                '        if isinstance(config, ExcludedTarget):\n'
                '            return 0\n'
            ),
        ),
    ),
    MoveSpec(
        'Probe recovery start and worker', 7,
        'scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_recovery_missing_mirror_returns_before_claim_lock',
        'scripts/build_targets/build_targets.py',
        Replacement(
            (
                '        mac_repository: claim_state.MacRepositoryIdentity | claim_state.WholeMacScope = claim_state.WHOLE_MAC\n'
                '        if target.platform == "macos":\n'
                '            mirror = claim_state.mac_repository_identity(args.repo_root)\n'
                '            if isinstance(mirror, claim_state.WholeMacScope):\n'
                '                return 0\n'
                '            saved = mirror.claim_repository()\n'
                '            if not isinstance(saved, claim_state.MacRepositoryIdentity):\n'
                '                return 0\n'
                '            mac_repository = saved\n'
                '            repository = eligibility.KnownRepository(mac_repository.mirror_name, mac_repository.key)\n'
                '        else:\n'
                '            repository = eligibility.repository_identity(Path(args.repo_root))\n'
                '        if isinstance(repository, eligibility.UnknownRepository):\n'
                '            return 0\n'
                '        paths = mac_test.state_paths(target.name)\n'
            ),
            (
                '        paths = mac_test.state_paths(target.name)\n'
                '        mac_repository: claim_state.MacRepositoryIdentity | claim_state.WholeMacScope = claim_state.WHOLE_MAC\n'
                '        if target.platform == "macos":\n'
                '            mirror = claim_state.mac_repository_identity(args.repo_root)\n'
                '            if isinstance(mirror, claim_state.WholeMacScope):\n'
                '                return 0\n'
                '            saved = mirror.claim_repository()\n'
                '            if not isinstance(saved, claim_state.MacRepositoryIdentity):\n'
                '                return 0\n'
                '            mac_repository = saved\n'
                '            repository = eligibility.KnownRepository(mac_repository.mirror_name, mac_repository.key)\n'
                '        else:\n'
                '            repository = eligibility.repository_identity(Path(args.repo_root))\n'
                '        if isinstance(repository, eligibility.UnknownRepository):\n'
                '            return 0\n'
            ),
        ),
    ),
    MoveSpec(
        'Probe recovery start and worker', 11,
        'scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_interrupted_fresh_claim_releases_the_exact_claim',
        'scripts/mac_test/offload.py',
        CannotMove('The interruption path raises after cleanup. The saved identity check runs only after a successful claim.'),
    ),
    MoveSpec(
        'Probe recovery start and worker', 12,
        'scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_recovery_rejects_missing_saved_mirror_before_copying',
        'scripts/build_targets/build_targets.py',
        Replacement(
            (
                '                        saved = controller.mac_repository\n'
                '                        if target.platform == "macos" and not isinstance(saved, claim_state.MacRepositoryIdentity):\n'
                '                            return 0\n'
                '                        if isinstance(saved, claim_state.MacRepositoryIdentity):\n'
                '                            if saved.mirror_name != repository.name:\n'
                '                                return 0\n'
                '                            repository = eligibility.KnownRepository(saved.mirror_name, saved.key)\n'
                '                        if not offload.copy_tracked_scripts(controller, config):\n'
                '                            return 0\n'
            ),
            (
                '                        if not offload.copy_tracked_scripts(controller, config):\n'
                '                            return 0\n'
                '                        saved = controller.mac_repository\n'
                '                        if target.platform == "macos" and not isinstance(saved, claim_state.MacRepositoryIdentity):\n'
                '                            return 0\n'
                '                        if isinstance(saved, claim_state.MacRepositoryIdentity):\n'
                '                            if saved.mirror_name != repository.name:\n'
                '                                return 0\n'
                '                            repository = eligibility.KnownRepository(saved.mirror_name, saved.key)\n'
            ),
        ),
    ),
    MoveSpec(
        'Probe recovery start and worker', 15,
        'scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_script_copy_rechecks_cleanliness_and_head_before_remote_stamp',
        'scripts/mac_test/offload.py',
        Replacement(
            (
                '    clean = controller.capture_copy(["git", "-C", str(root), "diff", "HEAD", "--quiet", "--", *paths])\n'
                '    current_commit = controller.capture_copy(["git", "-C", str(root), "rev-parse", "HEAD"],\n'
                '                                       CommandTimeLimit(config.probe_timeout_s))\n'
                '    if (not isinstance(clean, CommandOutput) or clean.status != 0\n'
                '            or not isinstance(current_commit, CommandOutput) or current_commit.status != 0\n'
                '            or current_commit.stdout != commit.stdout):\n'
                '        return False\n'
                '    stamp = controller.capture_copy([*ssh_prefix(config),\n'
                '        "printf \'%s\\\\n\' " + shlex.quote(commit.stdout.strip())\n'
                '        + \' > "$HOME/.claude/.build-target-script-commit"\'])\n'
            ),
            (
                '    stamp = controller.capture_copy([*ssh_prefix(config),\n'
                '        "printf \'%s\\\\n\' " + shlex.quote(commit.stdout.strip())\n'
                '        + \' > "$HOME/.claude/.build-target-script-commit"\'])\n'
                '    clean = controller.capture_copy(["git", "-C", str(root), "diff", "HEAD", "--quiet", "--", *paths])\n'
                '    current_commit = controller.capture_copy(["git", "-C", str(root), "rev-parse", "HEAD"],\n'
                '                                       CommandTimeLimit(config.probe_timeout_s))\n'
                '    if (not isinstance(clean, CommandOutput) or clean.status != 0\n'
                '            or not isinstance(current_commit, CommandOutput) or current_commit.status != 0\n'
                '            or current_commit.stdout != commit.stdout):\n'
                '        return False\n'
            ),
        ),
    ),
    MoveSpec(
        'command_probe_backoff', 1,
        'scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_inactive_backoff_returns_before_target_lookup',
        'scripts/build_targets/build_targets.py',
        Replacement(
            (
                '    if not isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff):\n'
                '        return 0\n'
                '    if not probe:\n'
                '        return 1\n'
                '    config = ssh_target_config(target_config.configured_ssh_target(name))\n'
            ),
            (
                '    config = ssh_target_config(target_config.configured_ssh_target(name)) if probe else None\n'
                '    if not isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff):\n'
                '        return 0\n'
                '    if config is None:\n'
                '        return 1\n'
            ),
        ),
    ),
    MoveSpec(
        'command_probe_backoff', 2,
        'scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_active_backoff_without_probe_skips_settings_and_publication',
        'scripts/build_targets/build_targets.py',
        Replacement(
            (
                '    if not probe:\n'
                '        return 1\n'
                '    config = ssh_target_config(target_config.configured_ssh_target(name))\n'
            ),
            (
                '    config = ssh_target_config(target_config.configured_ssh_target(name))\n'
                '    if not probe:\n'
                '        return 1\n'
            ),
        ),
    ),
    MoveSpec(
        'command_probe_backoff', 4,
        'scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_failed_backoff_probe_preserves_the_mark',
        'scripts/build_targets/build_targets.py',
        Replacement(
            (
                '    probe_started_ns = time.time_ns()\n'
                '    if isinstance(offload.probe_reachability(offload.ProcessController(), config), offload.UnreachableHost):\n'
                '        return 1\n'
                '    offload.record_reachable(name, probe_started_ns=probe_started_ns)\n'
            ),
            (
                '    probe_started_ns = time.time_ns()\n'
                '    offload.record_reachable(name, probe_started_ns=probe_started_ns)\n'
                '    if isinstance(offload.probe_reachability(offload.ProcessController(), config), offload.UnreachableHost):\n'
                '        return 1\n'
            ),
        ),
    ),
    MoveSpec(
        'command_probe_backoff', 5,
        'scripts.build_targets.test_step_one_rows.StepOneRows.test_reachable_probe_clears_the_previous_failure',
        'scripts/build_targets/build_targets.py',
        Replacement(
            (
                '    offload.record_reachable(name, probe_started_ns=probe_started_ns)\n'
                '    return int(isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff))\n'
            ),
            (
                '    active = isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff)\n'
                '    offload.record_reachable(name, probe_started_ns=probe_started_ns)\n'
                '    return int(active)\n'
            ),
        ),
    ),
    MoveSpec(
        'command_probe_backoff', 6,
        'scripts.build_targets.test_step_one_rows.StepOneRows.test_probe_backoff_rechecks_the_timer_after_success',
        'scripts/build_targets/build_targets.py',
        CannotMove('The repeated timer read determines the final result.'),
    ),
    MoveSpec(
        'Admission provider dispatch', 1,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_unrecorded_provider_request_refuses_before_claim_paths',
        'scripts/build_queue/admission_service.py',
        Replacement(
            (
                '        request = self.host_requests.get(key)\n'
                '        if request is None:\n'
                '            return placement.HostEvidenceUnavailable(key, self.clock.now(), "the placement request is unavailable")\n'
                '        if destination.provider not in ("mac", "ssh"):\n'
                '            return placement.HostEvidenceUnavailable(key, self.clock.now(), "provider uses its existing admission path")\n'
                '        if destination.provider == "ssh" and destination.target == "mac-linux":\n'
                '            return self._read_mac_linux_guest(key)\n'
            ),
            (
                '        if destination.provider == "ssh" and destination.target == "mac-linux":\n'
                '            return self._read_mac_linux_guest(key)\n'
                '        request = self.host_requests.get(key)\n'
                '        if request is None:\n'
                '            return placement.HostEvidenceUnavailable(key, self.clock.now(), "the placement request is unavailable")\n'
                '        if destination.provider not in ("mac", "ssh"):\n'
                '            return placement.HostEvidenceUnavailable(key, self.clock.now(), "provider uses its existing admission path")\n'
            ),
        ),
    ),
    MoveSpec(
        'Admission provider dispatch', 4,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_hana_dispatch_passes_one_configuration_and_skips_mac_claim_scan',
        'scripts/build_queue/admission_service.py',
        CannotMove('The Hana transport branches return directly. The native Mac shared reader runs on a different path.'),
    ),
    MoveSpec(
        'Admission provider dispatch', 5,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_native_mac_cycle_reuses_one_failed_host_read',
        'scripts/build_queue/admission_service.py',
        Replacement(
            (
                '        cycle = _MAC_HOST_PROBE_CYCLE.get()\n'
                '        shared: _MacHostReading | _ReadProviderPerKey = _ReadProviderPerKey()\n'
                '        if destination.provider == "mac" and isinstance(cycle, _MacHostProbeCycle):\n'
                '            if isinstance(cycle.reading, _MacHostNotRead):\n'
                '                try:\n'
                '                    cycle.reading = self._read_mac_host(target, configuration, cycle)\n'
                '                except (OSError, UnicodeError, ValueError) as error:\n'
                '                    cycle.reading = _MacHostUnreadable(cycle.observed_at, str(error))\n'
                '            if isinstance(cycle.reading, _MacHostUnreadable):\n'
                '                return placement.HostEvidenceUnavailable(key, cycle.reading.observed_at, cycle.reading.reason)\n'
                '            shared = cycle.reading\n'
                '        sent = key.command_kind\n'
                '        kind = recorded_step_kind(key.step) if isinstance(sent, placement.CommandKindNotSent) else sent\n'
            ),
            (
                '        sent = key.command_kind\n'
                '        kind = recorded_step_kind(key.step) if isinstance(sent, placement.CommandKindNotSent) else sent\n'
                '        cycle = _MAC_HOST_PROBE_CYCLE.get()\n'
                '        shared: _MacHostReading | _ReadProviderPerKey = _ReadProviderPerKey()\n'
                '        if destination.provider == "mac" and isinstance(cycle, _MacHostProbeCycle):\n'
                '            if isinstance(cycle.reading, _MacHostNotRead):\n'
                '                try:\n'
                '                    cycle.reading = self._read_mac_host(target, configuration, cycle)\n'
                '                except (OSError, UnicodeError, ValueError) as error:\n'
                '                    cycle.reading = _MacHostUnreadable(cycle.observed_at, str(error))\n'
                '            if isinstance(cycle.reading, _MacHostUnreadable):\n'
                '                return placement.HostEvidenceUnavailable(key, cycle.reading.observed_at, cycle.reading.reason)\n'
                '            shared = cycle.reading\n'
            ),
        ),
    ),
    MoveSpec(
        'Admission provider dispatch', 7,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_shared_mac_policy_error_precedes_claim_paths_for_that_key',
        'scripts/build_queue/admission_service.py',
        Replacement(
            (
                '        if build_targets.mac_run_bypasses_repository_policy(target, kind):\n'
                '            eligibility = placement.AllowedHost()\n'
                '        elif kind not in placement.STEP_COMMAND_KINDS:\n'
                '            # The target can never run this command, so a pinned step refuses at once.\n'
                '            return placement.FreshHostEvidence(key, observed_at, "", placement.FixedExclusion("command"))\n'
                '        else:\n'
                '            if isinstance(shared, _MacHostReading):\n'
                '                policy = shared.policies[key]\n'
                '                if isinstance(policy, placement.HostEvidenceUnavailable):\n'
                '                    return policy\n'
                '                answer = self._mac_step_eligibility(target, key, policy, shared)\n'
                '            elif isinstance(target, target_config.SshTarget):\n'
                '                recover = target.platform == "macos" and self._begin_mac_backoff_probe(target.name)\n'
                '                try:\n'
                '                    answer = build_targets.ssh_target_eligibility(target, Path(request.constraints.repository),\n'
                '                        request.constraints.package, kind, target_config.ANY_ELIGIBLE_TARGET, new_step=True,\n'
                '                        session=key.session, configuration=configuration, mac_scope=destination.scope,\n'
                '                        recover_mac_backoff=recover, request_disk_recovery=self._request_mac_disk_recovery)\n'
                '                finally:\n'
                '                    if recover:\n'
                '                        with self.mac_recovery_lock:\n'
                '                            self.mac_recovery_retry_at[target.name] = self.clock.monotonic() + self._waiting_pass_interval()\n'
                '            else:\n'
                '                answer = build_targets.mac_target_eligibility(target, Path(request.constraints.repository),\n'
                '                    request.constraints.package, kind, target_config.ANY_ELIGIBLE_TARGET, session=key.session,\n'
                '                    configuration=configuration, mac_scope=destination.scope,\n'
                '                    request_disk_recovery=self._request_mac_disk_recovery)\n'
                '            if isinstance(answer, build_targets.MacDiskRecoveryPending):\n'
                '                disk_recovery = answer\n'
                '            eligibility = (placement.TemporaryExclusion(answer.reason)\n'
                '                if isinstance(answer, target_config.ExcludedTarget) else placement.AllowedHost())\n'
                '        paths = claim_state.state_paths(destination.target)\n'
            ),
            (
                '        paths = claim_state.state_paths(destination.target)\n'
                '        if build_targets.mac_run_bypasses_repository_policy(target, kind):\n'
                '            eligibility = placement.AllowedHost()\n'
                '        elif kind not in placement.STEP_COMMAND_KINDS:\n'
                '            # The target can never run this command, so a pinned step refuses at once.\n'
                '            return placement.FreshHostEvidence(key, observed_at, "", placement.FixedExclusion("command"))\n'
                '        else:\n'
                '            if isinstance(shared, _MacHostReading):\n'
                '                policy = shared.policies[key]\n'
                '                if isinstance(policy, placement.HostEvidenceUnavailable):\n'
                '                    return policy\n'
                '                answer = self._mac_step_eligibility(target, key, policy, shared)\n'
                '            elif isinstance(target, target_config.SshTarget):\n'
                '                recover = target.platform == "macos" and self._begin_mac_backoff_probe(target.name)\n'
                '                try:\n'
                '                    answer = build_targets.ssh_target_eligibility(target, Path(request.constraints.repository),\n'
                '                        request.constraints.package, kind, target_config.ANY_ELIGIBLE_TARGET, new_step=True,\n'
                '                        session=key.session, configuration=configuration, mac_scope=destination.scope,\n'
                '                        recover_mac_backoff=recover, request_disk_recovery=self._request_mac_disk_recovery)\n'
                '                finally:\n'
                '                    if recover:\n'
                '                        with self.mac_recovery_lock:\n'
                '                            self.mac_recovery_retry_at[target.name] = self.clock.monotonic() + self._waiting_pass_interval()\n'
                '            else:\n'
                '                answer = build_targets.mac_target_eligibility(target, Path(request.constraints.repository),\n'
                '                    request.constraints.package, kind, target_config.ANY_ELIGIBLE_TARGET, session=key.session,\n'
                '                    configuration=configuration, mac_scope=destination.scope,\n'
                '                    request_disk_recovery=self._request_mac_disk_recovery)\n'
                '            if isinstance(answer, build_targets.MacDiskRecoveryPending):\n'
                '                disk_recovery = answer\n'
                '            eligibility = (placement.TemporaryExclusion(answer.reason)\n'
                '                if isinstance(answer, target_config.ExcludedTarget) else placement.AllowedHost())\n'
            ),
        ),
    ),
    MoveSpec(
        'Admission provider dispatch', 8,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_shared_mac_read_resolves_paths_again_without_rereading_claims',
        'scripts/build_queue/admission_service.py',
        CannotMove('The claim collection and lock use the path values resolved in this step.'),
    ),
    MoveSpec(
        'Admission provider dispatch', 9,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_per_key_mac_locks_and_sweeps_claims_after_eligibility',
        'scripts/build_queue/admission_service.py',
        Replacement(
            (
                '            with claim_state.locked(paths.lock):\n'
                '                held, _ = claim_state.sweep_mac_replacements(paths, claim_state.read_claims(paths))\n'
            ),
            (
                '            claims = claim_state.read_claims(paths)\n'
                '            with claim_state.locked(paths.lock):\n'
                '                held, _ = claim_state.sweep_mac_replacements(paths, claims)\n'
            ),
        ),
    ),
    MoveSpec(
        'Admission provider dispatch', 10,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_mac_capacity_recheck_sees_block_added_after_probe',
        'scripts/build_queue/admission_service.py',
        Replacement(
            (
                '        if (isinstance(eligibility, placement.AllowedHost)\n'
                '                and (isinstance(shared, _ReadProviderPerKey) or build_targets.mac_run_bypasses_repository_policy(target, kind))\n'
                '                and isinstance(target, target_config.SshTarget)\n'
                '                and target.platform == "macos"):\n'
                '            mac_answer = mac_test.free_now(paths, target.settings, Path(request.constraints.repository),\n'
                '                                           session=key.session, configuration=configuration,\n'
                '                                           mac_scope=destination.scope)\n'
                '            if mac_answer in ("blocked", "busy", "state"):\n'
                '                eligibility = placement.TemporaryExclusion(mac_answer)\n'
                '        adopted: list[placement.AdoptedProviderClaim] = []\n'
                '        cleanup: list[placement.RetainedCleanupClaim] = []\n'
                '        executions: list[tuple[placement.ProviderClaimReference, execution_identity.ExecutionEvidence]] = []\n'
                '        holder = placement.ResourceHolderUnknown()\n'
                '        diagnostic: placement.BusyProviderDiagnostic | placement.NoProviderDiagnostic = placement.NO_PROVIDER_DIAGNOSTIC\n'
                '        scope = destination.scope\n'
                '        if paths.platform == "linux":\n'
                '            scope = claim_state.target_claim_scope(paths, request.constraints.repository)\n'
            ),
            (
                '        scope = destination.scope\n'
                '        if paths.platform == "linux":\n'
                '            scope = claim_state.target_claim_scope(paths, request.constraints.repository)\n'
                '        if (isinstance(eligibility, placement.AllowedHost)\n'
                '                and (isinstance(shared, _ReadProviderPerKey) or build_targets.mac_run_bypasses_repository_policy(target, kind))\n'
                '                and isinstance(target, target_config.SshTarget)\n'
                '                and target.platform == "macos"):\n'
                '            mac_answer = mac_test.free_now(paths, target.settings, Path(request.constraints.repository),\n'
                '                                           session=key.session, configuration=configuration,\n'
                '                                           mac_scope=destination.scope)\n'
                '            if mac_answer in ("blocked", "busy", "state"):\n'
                '                eligibility = placement.TemporaryExclusion(mac_answer)\n'
                '        adopted: list[placement.AdoptedProviderClaim] = []\n'
                '        cleanup: list[placement.RetainedCleanupClaim] = []\n'
                '        executions: list[tuple[placement.ProviderClaimReference, execution_identity.ExecutionEvidence]] = []\n'
                '        holder = placement.ResourceHolderUnknown()\n'
                '        diagnostic: placement.BusyProviderDiagnostic | placement.NoProviderDiagnostic = placement.NO_PROVIDER_DIAGNOSTIC\n'
            ),
        ),
    ),
    MoveSpec(
        'Admission provider dispatch', 11,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_linux_scope_is_resolved_again_before_selecting_a_holder',
        'scripts/build_queue/admission_service.py',
        CannotMove('The holder scan needs the scope from this step to filter claims.'),
    ),
    MoveSpec(
        'Admission provider dispatch', 12,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_kept_mac_claim_sets_cleanup_diagnostic_before_work_check',
        'scripts/build_queue/admission_service.py',
        Replacement(
            (
                '            if paths.platform == "macos" and (mac_test.run_is_kept(claim.record) or claim.record.get("cleanup_pending")):\n'
                '                if isinstance(diagnostic, placement.NoProviderDiagnostic):\n'
                '                    diagnostic = placement.BusyProviderDiagnostic(\n'
                '                        destination.target, claim.record["what"] + " (kept for cleanup)", claim.record["since"])\n'
                '                continue\n'
                '            if mac_test.run_holds_work(claim.record):\n'
                '                diagnostic = placement.BusyProviderDiagnostic(destination.target, claim.record["what"], claim.record["since"])\n'
                '                session_id = claim.record.get("holder_session", "")\n'
                '                if session_id and session_id != claim_state.session_id(key.session):\n'
                '                    holder = placement.ResourceHolderSession(session_id)\n'
                '                    break\n'
            ),
            (
                '            session_id = claim.record.get("holder_session", "")\n'
                '            if paths.platform == "macos" and (mac_test.run_is_kept(claim.record) or claim.record.get("cleanup_pending")):\n'
                '                if isinstance(diagnostic, placement.NoProviderDiagnostic):\n'
                '                    diagnostic = placement.BusyProviderDiagnostic(\n'
                '                        destination.target, claim.record["what"] + " (kept for cleanup)", claim.record["since"])\n'
                '                continue\n'
                '            if mac_test.run_holds_work(claim.record):\n'
                '                diagnostic = placement.BusyProviderDiagnostic(destination.target, claim.record["what"], claim.record["since"])\n'
                '                if session_id and session_id != claim_state.session_id(key.session):\n'
                '                    holder = placement.ResourceHolderSession(session_id)\n'
                '                    break\n'
            ),
        ),
    ),
    MoveSpec(
        'Admission provider dispatch', 13,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_holder_scan_stops_at_first_foreign_live_session',
        'scripts/build_queue/admission_service.py',
        Replacement(
            (
                '        scope = destination.scope\n'
                '        if paths.platform == "linux":\n'
                '            scope = claim_state.target_claim_scope(paths, request.constraints.repository)\n'
                '        for claim in held:\n'
                '            if not mac_test.claim_blocks_scope(paths, claim, scope):\n'
                '                continue\n'
                '            if paths.platform == "macos" and (mac_test.run_is_kept(claim.record) or claim.record.get("cleanup_pending")):\n'
                '                if isinstance(diagnostic, placement.NoProviderDiagnostic):\n'
                '                    diagnostic = placement.BusyProviderDiagnostic(\n'
                '                        destination.target, claim.record["what"] + " (kept for cleanup)", claim.record["since"])\n'
                '                continue\n'
                '            if mac_test.run_holds_work(claim.record):\n'
                '                diagnostic = placement.BusyProviderDiagnostic(destination.target, claim.record["what"], claim.record["since"])\n'
                '                session_id = claim.record.get("holder_session", "")\n'
                '                if session_id and session_id != claim_state.session_id(key.session):\n'
                '                    holder = placement.ResourceHolderSession(session_id)\n'
                '                    break\n'
                '        generation = ""\n'
                '        for claim in held:\n'
                '            record = claim.record\n'
                '            if "remote_host" not in record or "replaced_reservation" in record:\n'
                '                continue\n'
                '            reference_scope = claim.scope\n'
                '            if paths.platform == "macos":\n'
                '                saved = self.assignments.get(execution_identity.attempt_key(record["episode"], record["attempt"]))\n'
                '                if saved is not None:\n'
                '                    assigned = saved.assignment.destination\n'
                '                    if (assigned.provider == destination.provider and assigned.target == destination.target\n'
                '                            and claim.matches_mac_assignment_scope(assigned.scope)):\n'
                '                        reference_scope = assigned.scope\n'
                '            reference = placement.ProviderClaimReference(destination.provider, destination.target, reference_scope,\n'
                '                record["claim_id"], record["episode"], record["attempt"])\n'
                '            session_id = record["submitting_session"]\n'
                '            session = OwningSession(session_id) if session_id else NoOwningSession()\n'
                '            if record.get("cleanup_pending", False):\n'
                '                cleanup.append(placement.RetainedCleanupClaim(reference, "provider cleanup remains unresolved"))\n'
                '                executions.append((reference, execution_identity.ExecutionEvidenceUnavailable("provider cleanup remains unresolved", self.clock.now())))\n'
                '                continue\n'
                '            adopted.append(placement.AdoptedProviderClaim(reference,\n'
                '                placement.ClaimHolderIdentity(self.host, record["pid"], record["proc_start"]),\n'
                '                session, record["remote_host"], record.get("instance_generation", "")))\n'
                '            execution = (self._mac_claim_execution(shared, claim, record) if isinstance(shared, _MacHostReading)\n'
                '                         else self._observe_provider_execution(request, destination, claim.path,\n'
                '                                                               record, paths.platform, configuration))\n'
                '            executions.append((reference, execution))\n'
            ),
            (
                '        generation = ""\n'
                '        for claim in held:\n'
                '            record = claim.record\n'
                '            if "remote_host" not in record or "replaced_reservation" in record:\n'
                '                continue\n'
                '            reference_scope = claim.scope\n'
                '            if paths.platform == "macos":\n'
                '                saved = self.assignments.get(execution_identity.attempt_key(record["episode"], record["attempt"]))\n'
                '                if saved is not None:\n'
                '                    assigned = saved.assignment.destination\n'
                '                    if (assigned.provider == destination.provider and assigned.target == destination.target\n'
                '                            and claim.matches_mac_assignment_scope(assigned.scope)):\n'
                '                        reference_scope = assigned.scope\n'
                '            reference = placement.ProviderClaimReference(destination.provider, destination.target, reference_scope,\n'
                '                record["claim_id"], record["episode"], record["attempt"])\n'
                '            session_id = record["submitting_session"]\n'
                '            session = OwningSession(session_id) if session_id else NoOwningSession()\n'
                '            if record.get("cleanup_pending", False):\n'
                '                cleanup.append(placement.RetainedCleanupClaim(reference, "provider cleanup remains unresolved"))\n'
                '                executions.append((reference, execution_identity.ExecutionEvidenceUnavailable("provider cleanup remains unresolved", self.clock.now())))\n'
                '                continue\n'
                '            adopted.append(placement.AdoptedProviderClaim(reference,\n'
                '                placement.ClaimHolderIdentity(self.host, record["pid"], record["proc_start"]),\n'
                '                session, record["remote_host"], record.get("instance_generation", "")))\n'
                '            execution = (self._mac_claim_execution(shared, claim, record) if isinstance(shared, _MacHostReading)\n'
                '                         else self._observe_provider_execution(request, destination, claim.path,\n'
                '                                                               record, paths.platform, configuration))\n'
                '            executions.append((reference, execution))\n'
                '        scope = destination.scope\n'
                '        if paths.platform == "linux":\n'
                '            scope = claim_state.target_claim_scope(paths, request.constraints.repository)\n'
                '        for claim in held:\n'
                '            if not mac_test.claim_blocks_scope(paths, claim, scope):\n'
                '                continue\n'
                '            if paths.platform == "macos" and (mac_test.run_is_kept(claim.record) or claim.record.get("cleanup_pending")):\n'
                '                if isinstance(diagnostic, placement.NoProviderDiagnostic):\n'
                '                    diagnostic = placement.BusyProviderDiagnostic(\n'
                '                        destination.target, claim.record["what"] + " (kept for cleanup)", claim.record["since"])\n'
                '                continue\n'
                '            if mac_test.run_holds_work(claim.record):\n'
                '                diagnostic = placement.BusyProviderDiagnostic(destination.target, claim.record["what"], claim.record["since"])\n'
                '                session_id = claim.record.get("holder_session", "")\n'
                '                if session_id and session_id != claim_state.session_id(key.session):\n'
                '                    holder = placement.ResourceHolderSession(session_id)\n'
                '                    break\n'
            ),
        ),
    ),
    MoveSpec(
        'Admission provider dispatch', 14,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_provider_projection_retains_cleanup_and_skips_local_claims',
        'scripts/build_queue/admission_service.py',
        Replacement(
            (
                '            adopted.append(placement.AdoptedProviderClaim(reference,\n'
                '                placement.ClaimHolderIdentity(self.host, record["pid"], record["proc_start"]),\n'
                '                session, record["remote_host"], record.get("instance_generation", "")))\n'
                '            execution = (self._mac_claim_execution(shared, claim, record) if isinstance(shared, _MacHostReading)\n'
                '                         else self._observe_provider_execution(request, destination, claim.path,\n'
                '                                                               record, paths.platform, configuration))\n'
            ),
            (
                '            execution = (self._mac_claim_execution(shared, claim, record) if isinstance(shared, _MacHostReading)\n'
                '                         else self._observe_provider_execution(request, destination, claim.path,\n'
                '                                                               record, paths.platform, configuration))\n'
                '            adopted.append(placement.AdoptedProviderClaim(reference,\n'
                '                placement.ClaimHolderIdentity(self.host, record["pid"], record["proc_start"]),\n'
                '                session, record["remote_host"], record.get("instance_generation", "")))\n'
            ),
        ),
    ),
    MoveSpec(
        'Admission provider dispatch', 15,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_per_key_provider_observes_each_adopted_claim_once',
        'scripts/build_queue/admission_service.py',
        Replacement(
            (
                '        for claim in held:\n'
                '            record = claim.record\n'
                '            if "remote_host" not in record or "replaced_reservation" in record:\n'
                '                continue\n'
                '            reference_scope = claim.scope\n'
                '            if paths.platform == "macos":\n'
                '                saved = self.assignments.get(execution_identity.attempt_key(record["episode"], record["attempt"]))\n'
                '                if saved is not None:\n'
                '                    assigned = saved.assignment.destination\n'
                '                    if (assigned.provider == destination.provider and assigned.target == destination.target\n'
                '                            and claim.matches_mac_assignment_scope(assigned.scope)):\n'
                '                        reference_scope = assigned.scope\n'
                '            reference = placement.ProviderClaimReference(destination.provider, destination.target, reference_scope,\n'
                '                record["claim_id"], record["episode"], record["attempt"])\n'
                '            session_id = record["submitting_session"]\n'
                '            session = OwningSession(session_id) if session_id else NoOwningSession()\n'
                '            if record.get("cleanup_pending", False):\n'
                '                cleanup.append(placement.RetainedCleanupClaim(reference, "provider cleanup remains unresolved"))\n'
                '                executions.append((reference, execution_identity.ExecutionEvidenceUnavailable("provider cleanup remains unresolved", self.clock.now())))\n'
                '                continue\n'
                '            adopted.append(placement.AdoptedProviderClaim(reference,\n'
                '                placement.ClaimHolderIdentity(self.host, record["pid"], record["proc_start"]),\n'
                '                session, record["remote_host"], record.get("instance_generation", "")))\n'
                '            execution = (self._mac_claim_execution(shared, claim, record) if isinstance(shared, _MacHostReading)\n'
                '                         else self._observe_provider_execution(request, destination, claim.path,\n'
                '                                                               record, paths.platform, configuration))\n'
                '            executions.append((reference, execution))\n'
                '        observed_at = shared.observed_at if isinstance(shared, _MacHostReading) else self.clock.now()\n'
            ),
            (
                '        observed_at = shared.observed_at if isinstance(shared, _MacHostReading) else self.clock.now()\n'
                '        for claim in held:\n'
                '            record = claim.record\n'
                '            if "remote_host" not in record or "replaced_reservation" in record:\n'
                '                continue\n'
                '            reference_scope = claim.scope\n'
                '            if paths.platform == "macos":\n'
                '                saved = self.assignments.get(execution_identity.attempt_key(record["episode"], record["attempt"]))\n'
                '                if saved is not None:\n'
                '                    assigned = saved.assignment.destination\n'
                '                    if (assigned.provider == destination.provider and assigned.target == destination.target\n'
                '                            and claim.matches_mac_assignment_scope(assigned.scope)):\n'
                '                        reference_scope = assigned.scope\n'
                '            reference = placement.ProviderClaimReference(destination.provider, destination.target, reference_scope,\n'
                '                record["claim_id"], record["episode"], record["attempt"])\n'
                '            session_id = record["submitting_session"]\n'
                '            session = OwningSession(session_id) if session_id else NoOwningSession()\n'
                '            if record.get("cleanup_pending", False):\n'
                '                cleanup.append(placement.RetainedCleanupClaim(reference, "provider cleanup remains unresolved"))\n'
                '                executions.append((reference, execution_identity.ExecutionEvidenceUnavailable("provider cleanup remains unresolved", self.clock.now())))\n'
                '                continue\n'
                '            adopted.append(placement.AdoptedProviderClaim(reference,\n'
                '                placement.ClaimHolderIdentity(self.host, record["pid"], record["proc_start"]),\n'
                '                session, record["remote_host"], record.get("instance_generation", "")))\n'
                '            execution = (self._mac_claim_execution(shared, claim, record) if isinstance(shared, _MacHostReading)\n'
                '                         else self._observe_provider_execution(request, destination, claim.path,\n'
                '                                                               record, paths.platform, configuration))\n'
                '            executions.append((reference, execution))\n'
            ),
        ),
    ),
    MoveSpec(
        'Admission provider dispatch', 16,
        'scripts.build_queue.test_step_one_rows.StepOneRows.test_provider_evidence_includes_pending_disk_recovery',
        'scripts/build_queue/admission_service.py',
        CannotMove('This path returns host evidence. There is no next step.'),
    ),
    MoveSpec(
        'Admission shared macOS reading', 6,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_shared_mac_off_skips_recovery_and_ssh',
        'scripts/build_queue/admission_service.py',
        Replacement(
            (
                '        if not configuration.value("offload", conf.on_off) and not mirrors:\n'
                '            return _MacHostExcluded("off")\n'
                '        recover = self._begin_mac_backoff_probe(name)\n'
            ),
            (
                '        recover = self._begin_mac_backoff_probe(name)\n'
                '        if not configuration.value("offload", conf.on_off) and not mirrors:\n'
                '            return _MacHostExcluded("off")\n'
            ),
        ),
    ),
    MoveSpec(
        'Admission shared macOS reading', 12,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_shared_mac_backoff_from_ssh_wins_over_failed_probe',
        'scripts/build_queue/admission_service.py',
        Replacement(
            (
                '            if isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff):\n'
                '                return _MacHostExcluded("backoff")\n'
                '            if isinstance(probe, offload.UnavailableProbe):\n'
                '                offload.write_backoff(time.time() + configuration.number("unreachable_backoff_s"), name, wait=not recover)\n'
                '                return _MacHostExcluded("unreachable")\n'
            ),
            (
                '            if isinstance(probe, offload.UnavailableProbe):\n'
                '                offload.write_backoff(time.time() + configuration.number("unreachable_backoff_s"), name, wait=not recover)\n'
                '            if isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff):\n'
                '                return _MacHostExcluded("backoff")\n'
                '            if isinstance(probe, offload.UnavailableProbe):\n'
                '                return _MacHostExcluded("unreachable")\n'
            ),
        ),
    ),
    MoveSpec(
        'Admission shared macOS reading', 17,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_shared_mac_policy_exclusion_skips_capacity_and_disk_check',
        'scripts/build_queue/admission_service.py',
        Replacement(
            (
                '        if isinstance(repository, target_config.ExcludedTarget):\n'
                '            return repository\n'
                '        name = key.destination.target\n'
                '        paths = claim_state.state_paths(name)\n'
            ),
            (
                '        paths = claim_state.state_paths(key.destination.target)\n'
                '        if isinstance(repository, target_config.ExcludedTarget):\n'
                '            return repository\n'
                '        name = key.destination.target\n'
            ),
        ),
    ),
    MoveSpec(
        'Admission Mac disk recovery callback', 3,
        'scripts.build_queue.test_step_one_rows.StepOneRows.test_recovery_reports_io_error_from_outside_the_map_lock',
        'scripts/build_queue/admission_service.py',
        Replacement(
            (
                '            try:\n'
                '                sweep()\n'
                '            except (OSError, ValueError) as error:\n'
                '                print(f"memory admission: Mac disk recovery failed: {error}", file=sys.stderr)\n'
                '            finally:\n'
                '                with self.mac_recovery_lock:\n'
                '                    del self.mac_disk_recoveries[host]\n'
                '                    # The immediate probe can still report low disk space.\n'
                '                    self.mac_disk_retry_at[host] = self.clock.monotonic() + self._waiting_pass_interval()\n'
                '                    for (provider, _), worker in self.host_targets.items():\n'
                '                        if provider == "mac":\n'
                '                            worker.expedite_all()\n'
            ),
            (
                '            with self.mac_recovery_lock:\n'
                '                del self.mac_disk_recoveries[host]\n'
                '                self.mac_disk_retry_at[host] = self.clock.monotonic() + self._waiting_pass_interval()\n'
                '                for (provider, _), worker in self.host_targets.items():\n'
                '                    if provider == "mac":\n'
                '                        worker.expedite_all()\n'
                '            try:\n'
                '                sweep()\n'
                '            except (OSError, ValueError) as error:\n'
                '                print(f"memory admission: Mac disk recovery failed: {error}", file=sys.stderr)\n'
            ),
        ),
    ),
    MoveSpec(
        'Admission Mac disk recovery callback', 4,
        'scripts.build_queue.test_step_one_rows.StepOneRows.test_recovery_completion_clears_active_and_expedites_mac',
        'scripts/build_queue/admission_service.py',
        CannotMove('The worker finishes after it clears the active sweep and expedites the evidence workers.'),
    ),
    MoveSpec(
        'Admission per-claim SSH observation', 1,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_claim_observation_checks_backoff_before_mirror_or_ssh',
        'scripts/build_queue/admission_service.py',
        Replacement(
            (
                '        if isinstance(eligibility.read_backoff(time.time(), destination.target), eligibility.ActiveBackoff):\n'
                '            return execution_identity.ExecutionEvidenceUnavailable("provider retry backoff is active", self.clock.now())\n'
                '        if platform == "macos":\n'
                '            saved = claim_state.saved_mac_repository(record)\n'
                '            if not isinstance(saved, claim_state.MacMirrorIdentity):\n'
                '                return execution_identity.ExecutionEvidenceUnavailable("the claim has no saved Mac mirror", self.clock.now())\n'
                '            repository = eligibility.KnownRepository(saved.mirror_name, saved.key)\n'
                '        else:\n'
                '            repository = eligibility.repository_identity(Path(request.constraints.repository))\n'
                '            if not isinstance(repository, eligibility.KnownRepository):\n'
                '                return execution_identity.ExecutionEvidenceUnavailable("repository execution scope is unavailable", self.clock.now())\n'
            ),
            (
                '        if platform == "macos":\n'
                '            saved = claim_state.saved_mac_repository(record)\n'
                '            if not isinstance(saved, claim_state.MacMirrorIdentity):\n'
                '                return execution_identity.ExecutionEvidenceUnavailable("the claim has no saved Mac mirror", self.clock.now())\n'
                '            repository = eligibility.KnownRepository(saved.mirror_name, saved.key)\n'
                '        else:\n'
                '            repository = eligibility.repository_identity(Path(request.constraints.repository))\n'
                '            if not isinstance(repository, eligibility.KnownRepository):\n'
                '                return execution_identity.ExecutionEvidenceUnavailable("repository execution scope is unavailable", self.clock.now())\n'
                '        if isinstance(eligibility.read_backoff(time.time(), destination.target), eligibility.ActiveBackoff):\n'
                '            return execution_identity.ExecutionEvidenceUnavailable("provider retry backoff is active", self.clock.now())\n'
            ),
        ),
    ),
    MoveSpec(
        'Admission per-claim SSH observation', 2,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_claim_observation_requires_saved_mac_mirror_before_ssh',
        'scripts/build_queue/admission_service.py',
        CannotMove('The Linux repository lookup is the other branch. The selector on the Mac needs the saved mirror.'),
    ),
    MoveSpec(
        'Admission per-claim SSH observation', 3,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_linux_observation_requires_repository_before_ssh',
        'scripts/build_queue/admission_service.py',
        Replacement(
            (
                '        if platform == "macos":\n'
                '            saved = claim_state.saved_mac_repository(record)\n'
                '            if not isinstance(saved, claim_state.MacMirrorIdentity):\n'
                '                return execution_identity.ExecutionEvidenceUnavailable("the claim has no saved Mac mirror", self.clock.now())\n'
                '            repository = eligibility.KnownRepository(saved.mirror_name, saved.key)\n'
                '        else:\n'
                '            repository = eligibility.repository_identity(Path(request.constraints.repository))\n'
                '            if not isinstance(repository, eligibility.KnownRepository):\n'
                '                return execution_identity.ExecutionEvidenceUnavailable("repository execution scope is unavailable", self.clock.now())\n'
                '        slot = claim_state.legacy_linux_claim_name(claim_path)[1] if platform == "linux" else 1\n'
            ),
            (
                '        slot = claim_state.legacy_linux_claim_name(claim_path)[1] if platform == "linux" else 1\n'
                '        if platform == "macos":\n'
                '            saved = claim_state.saved_mac_repository(record)\n'
                '            if not isinstance(saved, claim_state.MacMirrorIdentity):\n'
                '                return execution_identity.ExecutionEvidenceUnavailable("the claim has no saved Mac mirror", self.clock.now())\n'
                '            repository = eligibility.KnownRepository(saved.mirror_name, saved.key)\n'
                '        else:\n'
                '            repository = eligibility.repository_identity(Path(request.constraints.repository))\n'
                '            if not isinstance(repository, eligibility.KnownRepository):\n'
                '                return execution_identity.ExecutionEvidenceUnavailable("repository execution scope is unavailable", self.clock.now())\n'
            ),
        ),
    ),
    MoveSpec(
        'Admission per-claim SSH observation', 4,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_linux_observation_selects_the_recorded_slot_before_ssh',
        'scripts/build_queue/admission_service.py',
        Replacement(
            (
                '        slot = claim_state.legacy_linux_claim_name(claim_path)[1] if platform == "linux" else 1\n'
                "        script = offload.mirror_selector_script(repository, destination.target, slot) + r'''\n"
                'placement_pids=$(select_leftovers) || exit 1\n'
                'for placement_pid in $placement_pids; do\n'
                '    placement_start=$(ps -p "$placement_pid" -o lstart=) || continue\n'
                '    [ -n "$placement_start" ] || continue\n'
                '    printf \'%s\\t%s\\n\' "$placement_pid" "$placement_start"\n'
                'done\n'
                "'''\n"
                '        host = record["remote_host"]\n'
            ),
            (
                '        host = record["remote_host"]\n'
                '        slot = claim_state.legacy_linux_claim_name(claim_path)[1] if platform == "linux" else 1\n'
                "        script = offload.mirror_selector_script(repository, destination.target, slot) + r'''\n"
                'placement_pids=$(select_leftovers) || exit 1\n'
                'for placement_pid in $placement_pids; do\n'
                '    placement_start=$(ps -p "$placement_pid" -o lstart=) || continue\n'
                '    [ -n "$placement_start" ] || continue\n'
                '    printf \'%s\\t%s\\n\' "$placement_pid" "$placement_start"\n'
                'done\n'
                "'''\n"
            ),
        ),
    ),
    MoveSpec(
        'Admission per-claim SSH observation', 5,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_claim_observation_uses_saved_host_and_registry_timeout',
        'scripts/build_queue/admission_service.py',
        CannotMove('The SSH reply check uses the result from this command.'),
    ),
    MoveSpec(
        'Admission per-claim SSH observation', 6,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_claim_observation_uses_first_valid_ssh_line_without_backoff',
        'scripts/build_queue/admission_service.py',
        Replacement(
            (
                '            if result.returncode == 0:\n'
                '                for line in result.stdout.splitlines():\n'
                '                    pid, separator, start = line.partition("\\t")\n'
                '                    if separator and pid.isdecimal() and int(pid) > 0 and start.strip():\n'
                '                        return execution_identity.ObservedExecution(execution_identity.ProcessExecution(\n'
                '                            host, record.get("instance_generation", ""), int(pid), start.strip()))\n'
                '                return execution_identity.ExecutionEvidenceUnavailable("remote execution remains unresolved", self.clock.now())\n'
                '        except (OSError, ValueError, subprocess.TimeoutExpired):\n'
                '            pass\n'
                '        offload.write_backoff(time.time() + config.number("unreachable_backoff_s"), destination.target)\n'
                '        return execution_identity.ExecutionEvidenceUnavailable("remote execution remains unresolved", self.clock.now())\n'
            ),
            (
                '            offload.write_backoff(time.time() + config.number("unreachable_backoff_s"), destination.target)\n'
                '            if result.returncode == 0:\n'
                '                for line in result.stdout.splitlines():\n'
                '                    pid, separator, start = line.partition("\\t")\n'
                '                    if separator and pid.isdecimal() and int(pid) > 0 and start.strip():\n'
                '                        return execution_identity.ObservedExecution(execution_identity.ProcessExecution(\n'
                '                            host, record.get("instance_generation", ""), int(pid), start.strip()))\n'
                '                return execution_identity.ExecutionEvidenceUnavailable("remote execution remains unresolved", self.clock.now())\n'
                '        except (OSError, ValueError, subprocess.TimeoutExpired):\n'
                '            offload.write_backoff(time.time() + config.number("unreachable_backoff_s"), destination.target)\n'
                '        return execution_identity.ExecutionEvidenceUnavailable("remote execution remains unresolved", self.clock.now())\n'
            ),
        ),
    ),
    MoveSpec(
        'Admission per-claim SSH observation', 7,
        'scripts.build_queue.test_step_one_rows.StepOneRows.test_failed_claim_ssh_writes_retry_and_retains_the_claim',
        'scripts/build_queue/admission_service.py',
        CannotMove('This failure path writes backoff and returns. There is no next step.'),
    ),
    MoveSpec(
        'Admission mac-linux guest', 3,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_guest_backoff_missing_mark_still_reaches_block_and_settings',
        'scripts/build_queue/admission_service.py',
        Replacement(
            (
                '        backoff = mac_linux_backoff(started_at)\n'
                '        if isinstance(backoff, placement.TemporaryExclusion):\n'
                '            return placement.FreshHostEvidence(key, started_at, "", backoff)\n'
                '        block = mac_test.blocking_claim_block(mac_test.state_paths(), key.session)\n'
            ),
            (
                '        block = mac_test.blocking_claim_block(mac_test.state_paths(), key.session)\n'
                '        backoff = mac_linux_backoff(started_at)\n'
                '        if isinstance(backoff, placement.TemporaryExclusion):\n'
                '            return placement.FreshHostEvidence(key, started_at, "", backoff)\n'
            ),
        ),
    ),
    MoveSpec(
        'Admission mac-linux guest', 4,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_guest_checks_legacy_mac_block_before_reading_guest_settings',
        'scripts/build_queue/admission_service.py',
        CannotMove('The blocked exit checks the block returned by this read.'),
    ),
    MoveSpec(
        'Admission mac-linux guest', 5,
        'scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_foreign_mac_block_prevents_guest_settings_read_and_ssh',
        'scripts/build_queue/admission_service.py',
        Replacement(
            (
                '        if not isinstance(block, mac_test.NoMacBlock):\n'
                '            return placement.FreshHostEvidence(key, started_at, "", placement.TemporaryExclusion("blocked"))\n'
                '        try:\n'
                '            _ = mac_linux.read_guest_main(mac_linux.read_settings(backoff.registry))\n'
                '        except (mac_linux.GuestUnavailable, OSError, ValueError, subprocess.SubprocessError):\n'
                '            return placement.FreshHostEvidence(key, started_at, "", placement.TemporaryExclusion(MAC_LINUX_NO_ANSWER))\n'
            ),
            (
                '        try:\n'
                '            settings = mac_linux.read_settings(backoff.registry)\n'
                '            if not isinstance(block, mac_test.NoMacBlock):\n'
                '                return placement.FreshHostEvidence(key, started_at, "", placement.TemporaryExclusion("blocked"))\n'
                '            _ = mac_linux.read_guest_main(settings)\n'
                '        except (mac_linux.GuestUnavailable, OSError, ValueError, subprocess.SubprocessError):\n'
                '            return placement.FreshHostEvidence(key, started_at, "", placement.TemporaryExclusion(MAC_LINUX_NO_ANSWER))\n'
            ),
        ),
    ),
    MoveSpec(
        'Admission mac-linux guest', 6,
        'scripts.build_queue.test_step_one_rows.StepOneRows.test_guest_provider_reads_the_registry_and_validates_guest_settings',
        'scripts/build_queue/admission_service.py',
        CannotMove('The SSH command needs the guest settings and both hops from this step.'),
    ),
    MoveSpec(
        'Admission mac-linux guest', 7,
        'scripts.build_queue.test_step_one_rows.StepOneRows.test_guest_provider_runs_bounded_probe_for_main',
        'scripts/build_targets/mac_linux.py',
        CannotMove('The result check needs the reply from the guest command.'),
    ),
    MoveSpec(
        'Hana validate_assignment', 1,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_assignment_resolves_registry_before_transport_settings',
        'scripts/aws_target/hana_placement.py',
        CannotMove('The transport guard checks the transport returned by this step.'),
    ),
    MoveSpec(
        'Hana validate_assignment', 2,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_assignment_rejects_ordinary_ssh_before_loading_hana_policy',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '    if not isinstance(transport, HanaControlTransport):\n'
                "        return HanaClaimRefused('The assigned target does not use Hana control')\n"
                '    settings = read_settings(conf.read(transport.settings))\n'
            ),
            (
                '    settings = read_settings(conf.read(transport.settings))\n'
                '    if not isinstance(transport, HanaControlTransport):\n'
                "        return HanaClaimRefused('The assigned target does not use Hana control')\n"
            ),
        ),
    ),
    MoveSpec(
        'Hana validate_assignment', 3,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_assignment_reopens_the_workload_after_transport_selection',
        'scripts/aws_target/hana_placement_adapter.py',
        CannotMove('The disabled check uses the route settings from this read.'),
    ),
    MoveSpec(
        'Hana validate_assignment', 4,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_assignment_switch_refusal_precedes_holder_validation',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '    if isinstance(settings, DisabledHanaRoute):\n'
                "        return HanaClaimRefused('Hana is disabled')\n"
                "    if (destination.provider != 'ssh' or destination.host != transport.host or destination.slot != 1\n"
                '            or not isinstance(destination.scope, claim_state.RepositoryScope)\n'
                '            or destination.scope.key != settings.repository_key\n'
                '            or not isinstance(assignment.source_key, execution_identity.SourceKeyKnown)\n'
                '            or not assignment.source_key.key or not assignment.episode or not assignment.attempt):\n'
                "        return HanaClaimRefused('The assignment differs from the configured Hana scope')\n"
            ),
            (
                "    scope_differs = (destination.provider != 'ssh' or destination.host != transport.host or destination.slot != 1\n"
                '        or not isinstance(destination.scope, claim_state.RepositoryScope)\n'
                '        or (not isinstance(settings, DisabledHanaRoute) and destination.scope.key != settings.repository_key)\n'
                '        or not isinstance(assignment.source_key, execution_identity.SourceKeyKnown)\n'
                '        or not assignment.source_key.key or not assignment.episode or not assignment.attempt)\n'
                '    if isinstance(settings, DisabledHanaRoute):\n'
                "        return HanaClaimRefused('Hana is disabled')\n"
                '    if scope_differs:\n'
                "        return HanaClaimRefused('The assignment differs from the configured Hana scope')\n"
            ),
        ),
    ),
    MoveSpec(
        'Hana validate_assignment', 5,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_assignment_scope_refusal_precedes_holder_validation',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                "    if (destination.provider != 'ssh' or destination.host != transport.host or destination.slot != 1\n"
                '            or not isinstance(destination.scope, claim_state.RepositoryScope)\n'
                '            or destination.scope.key != settings.repository_key\n'
                '            or not isinstance(assignment.source_key, execution_identity.SourceKeyKnown)\n'
                '            or not assignment.source_key.key or not assignment.episode or not assignment.attempt):\n'
                "        return HanaClaimRefused('The assignment differs from the configured Hana scope')\n"
                '    if (holder.host != store.host_name() or holder.pid <= 0\n'
                '            or process_start.process_start(holder.pid) != process_start.Started(holder.start_time)):\n'
                "        return HanaClaimRefused('The local claim holder is not current')\n"
            ),
            (
                '    stale_holder = (holder.host != store.host_name() or holder.pid <= 0\n'
                '        or process_start.process_start(holder.pid) != process_start.Started(holder.start_time))\n'
                "    if (destination.provider != 'ssh' or destination.host != transport.host or destination.slot != 1\n"
                '            or not isinstance(destination.scope, claim_state.RepositoryScope)\n'
                '            or destination.scope.key != settings.repository_key\n'
                '            or not isinstance(assignment.source_key, execution_identity.SourceKeyKnown)\n'
                '            or not assignment.source_key.key or not assignment.episode or not assignment.attempt):\n'
                "        return HanaClaimRefused('The assignment differs from the configured Hana scope')\n"
                '    if stale_holder:\n'
                "        return HanaClaimRefused('The local claim holder is not current')\n"
            ),
        ),
    ),
    MoveSpec(
        'Hana validate_assignment', 6,
        'scripts.aws_target.test_step_one_rows.HanaClaimRows.test_assignment_reads_start_only_for_a_valid_local_pid',
        'scripts/aws_target/hana_placement_adapter.py',
        CannotMove('The return of the configured transport requires the current holder check to succeed.'),
    ),
    MoveSpec(
        'Hana validate_assignment', 7,
        'scripts.aws_target.test_step_one_rows.HanaClaimRows.test_valid_assignment_returns_the_configured_transport',
        'scripts/aws_target/hana_placement_adapter.py',
        CannotMove('This path returns the transport. There is no next step.'),
    ),
    MoveSpec(
        'Hana claim_assigned', 1,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_claim_refuses_controller_workload_before_taking_target_lock',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '    transport = validate_assignment(assignment, holder)\n'
                '    if isinstance(transport, HanaClaimRefused):\n'
                '        return transport\n'
                '    if controller.workload_path.resolve() != transport.settings.resolve():\n'
                "        return HanaClaimRefused('The lifecycle controller differs from the assigned workload')\n"
                '    destination = assignment.destination\n'
                '    execution = execution_identity.assigned_claim_id(assignment.episode, assignment.attempt)\n'
                "    reference = placement.ProviderClaimReference('ssh', destination.target, destination.scope,\n"
                '        execution, assignment.episode, assignment.attempt)\n'
                '    paths = claim_state.state_paths(destination.target)\n'
            ),
            (
                '    destination = assignment.destination\n'
                '    execution = execution_identity.assigned_claim_id(assignment.episode, assignment.attempt)\n'
                "    reference = placement.ProviderClaimReference('ssh', destination.target, destination.scope,\n"
                '        execution, assignment.episode, assignment.attempt)\n'
                '    paths = claim_state.state_paths(destination.target)\n'
                '    transport = validate_assignment(assignment, holder)\n'
                '    if isinstance(transport, HanaClaimRefused):\n'
                '        return transport\n'
                '    if controller.workload_path.resolve() != transport.settings.resolve():\n'
                "        return HanaClaimRefused('The lifecycle controller differs from the assigned workload')\n"
            ),
        ),
    ),
    MoveSpec(
        'Hana claim_assigned', 2,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_claim_resolves_registration_again_before_target_lock',
        'scripts/aws_target/hana_placement_adapter.py',
        CannotMove('The state lock needs the paths resolved in this step.'),
    ),
    MoveSpec(
        'Hana claim_assigned', 3,
        'scripts.aws_target.test_step_one_rows.HanaClaimRows.test_claim_holds_state_lock_when_reading_claims',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '        execution, assignment.episode, assignment.attempt)\n'
                '    paths = claim_state.state_paths(destination.target)\n'
                '    with claim_state.locked(paths.lock):\n'
                '        held = claim_state.read_claims(paths)\n'
            ),
            (
                '        execution, assignment.episode, assignment.attempt)\n'
                '    paths = claim_state.state_paths(destination.target)\n'
                '    held = claim_state.read_claims(paths)\n'
                '    with claim_state.locked(paths.lock):\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana claim_assigned', 4,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_claim_reads_target_claims_before_considering_the_controller',
        'scripts/aws_target/hana_placement_adapter.py',
        CannotMove('The busy check uses the claims and compares their exact identities.'),
    ),
    MoveSpec(
        'Hana claim_assigned', 5,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_foreign_target_claim_refuses_before_controller_lock',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '        held = claim_state.read_claims(paths)\n'
                '        for old in held:\n'
                '            previous = old.record\n'
                "            if (old.scope != destination.scope or previous['claim_id'] != execution\n"
                "                    or previous['episode'] != assignment.episode or previous['attempt'] != assignment.attempt\n"
                "                    or previous['pid'] != holder.pid or previous['proc_start'] != holder.start_time\n"
                "                    or previous['submitting_session'] != claim_state.session_id(assignment.session)):\n"
                '                return HanaClaimRefused(box.HANA_CLAIM_BUSY)\n'
                '        if execution_command_settled(controller.directory, execution):\n'
                "            return HanaClaimRefused('The Hana attempt already has a settled command path')\n"
            ),
            (
                '        held = claim_state.read_claims(paths)\n'
                '        settled = execution_command_settled(controller.directory, execution)\n'
                '        for old in held:\n'
                '            previous = old.record\n'
                "            if (old.scope != destination.scope or previous['claim_id'] != execution\n"
                "                    or previous['episode'] != assignment.episode or previous['attempt'] != assignment.attempt\n"
                "                    or previous['pid'] != holder.pid or previous['proc_start'] != holder.start_time\n"
                "                    or previous['submitting_session'] != claim_state.session_id(assignment.session)):\n"
                '                return HanaClaimRefused(box.HANA_CLAIM_BUSY)\n'
                '        if settled:\n'
                "            return HanaClaimRefused('The Hana attempt already has a settled command path')\n"
            ),
        ),
    ),
    MoveSpec(
        'Hana claim_assigned', 10,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_claim_writes_execution_guard_before_reading_lifecycle',
        'scripts/aws_target/hana_box.py',
        Replacement(
            (
                '            if assigned:\n'
                '                self._bind_execution(execution)\n'
                '            row = self._read()\n'
            ),
            (
                '            row = self._read()\n'
                '            if assigned:\n'
                '                self._bind_execution(execution)\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana claim_assigned', 11,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_claim_reads_lifecycle_and_spending_before_stale_image_refusal',
        'scripts/aws_target/hana_box.py',
        Replacement(
            (
                '            row = self._read()\n'
                '            if isinstance(row, NoDeployment):\n'
                "                return ClaimRefused('Hana is unprovisioned')\n"
                '            if not self._spending().settings.enabled:\n'
                "                return ClaimRefused('Hana is disabled')\n"
                '            if not self.image_is_current(row.identity):\n'
                '                return ClaimRefused(HANA_IMAGE_STALE)\n'
                '            if row.state not in (Lifecycle.IDLE_STOPPED, Lifecycle.STARTING, Lifecycle.READY):\n'
                "                return ClaimRefused('Hana recovery must settle before another claim')\n"
                '            if isinstance(row.operation, PendingOperation) and row.operation.action == Action.STOP:\n'
                "                return ClaimRefused('The idle stop already owns the machine')\n"
                '            if row.claims:\n'
                '                return ClaimCommitted(row.claims[0]) if row.claims[0].execution == execution else ClaimRefused(HANA_CLAIM_BUSY)\n'
                '            pid = os.getpid()\n'
                '            process = process_start.process_start(pid)\n'
            ),
            (
                '            pid = os.getpid()\n'
                '            process = process_start.process_start(pid)\n'
                '            row = self._read()\n'
                '            if isinstance(row, NoDeployment):\n'
                "                return ClaimRefused('Hana is unprovisioned')\n"
                '            if not self._spending().settings.enabled:\n'
                "                return ClaimRefused('Hana is disabled')\n"
                '            if not self.image_is_current(row.identity):\n'
                '                return ClaimRefused(HANA_IMAGE_STALE)\n'
                '            if row.state not in (Lifecycle.IDLE_STOPPED, Lifecycle.STARTING, Lifecycle.READY):\n'
                "                return ClaimRefused('Hana recovery must settle before another claim')\n"
                '            if isinstance(row.operation, PendingOperation) and row.operation.action == Action.STOP:\n'
                "                return ClaimRefused('The idle stop already owns the machine')\n"
                '            if row.claims:\n'
                '                return ClaimCommitted(row.claims[0]) if row.claims[0].execution == execution else ClaimRefused(HANA_CLAIM_BUSY)\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana claim_assigned', 12,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_claim_reads_owner_start_before_saving_the_lifecycle_claim',
        'scripts/aws_target/hana_box.py',
        CannotMove('The saved lifecycle claim uses the owner identity from this process read.'),
    ),
    MoveSpec(
        'Hana claim_assigned', 13,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_claim_saves_lifecycle_before_inspection_and_target_publication',
        'scripts/aws_target/hana_box.py',
        CannotMove('The adapter checks the commit result before it can continue. A save refusal does not pass to that path.'),
    ),
    MoveSpec(
        'Hana claim_assigned', 14,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_claim_resource_hold_refuses_before_inspection_and_publication',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '        if isinstance(result, box.HanaResourcesHeld):\n'
                '            return HanaClaimResourcesHeld()\n'
                '        if isinstance(result, box.ClaimRefused):\n'
                '            return HanaClaimRefused(result.reason)\n'
                '        snapshot = controller.inspect()\n'
            ),
            (
                '        snapshot = controller.inspect()\n'
                '        if isinstance(result, box.HanaResourcesHeld):\n'
                '            return HanaClaimResourcesHeld()\n'
                '        if isinstance(result, box.ClaimRefused):\n'
                '            return HanaClaimRefused(result.reason)\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana claim_assigned', 15,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_claim_retains_lifecycle_commit_when_refreshed_read_fails',
        'scripts/aws_target/hana_placement_adapter.py',
        CannotMove('The generation and saved claim need a usable lifecycle snapshot.'),
    ),
    MoveSpec(
        'Hana read_assigned_adoption', 5,
        'scripts.aws_target.test_step_one_rows.HanaClaimRows.test_adoption_refuses_wrong_holder_and_pending_cleanup',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                "    if (record['claim_id'] != reference.claim_id or record['episode'] != reference.episode\n"
                "            or record['attempt'] != reference.attempt or record.get('repo_name') != scope.name\n"
                "            or record.get('repo_key') != scope.key\n"
                "            or record['pid'] != holder.pid or record['proc_start'] != holder.start_time\n"
                "            or record['submitting_session'] != claim_state.session_id(assignment.session)\n"
                "            or record.get('remote_host') != destination.host or record.get('cleanup_pending')):\n"
                "        return HanaClaimRefused('the exact claim is not adopted')\n"
                '    if (snapshot.state != box.Lifecycle.READY or not isinstance(snapshot.boot, box.VerifiedBoot)\n'
                '            or not any(claim.active and claim.execution == reference.claim_id for claim in snapshot.claims)\n'
                '            or not isinstance(snapshot.permit, box.DeliveredPermit)\n'
                '            or snapshot.permit.execution != reference.claim_id or snapshot.permit.expires <= controller.clock()):\n'
                "        return HanaClaimRefused('adoption evidence is stale: the Hana lifecycle has no active permit for this claim')\n"
            ),
            (
                '    stale_lifecycle = (snapshot.state != box.Lifecycle.READY or not isinstance(snapshot.boot, box.VerifiedBoot)\n'
                '        or not any(claim.active and claim.execution == reference.claim_id for claim in snapshot.claims)\n'
                '        or not isinstance(snapshot.permit, box.DeliveredPermit)\n'
                '        or snapshot.permit.execution != reference.claim_id or snapshot.permit.expires <= controller.clock())\n'
                "    if (record['claim_id'] != reference.claim_id or record['episode'] != reference.episode\n"
                "            or record['attempt'] != reference.attempt or record.get('repo_name') != scope.name\n"
                "            or record.get('repo_key') != scope.key\n"
                "            or record['pid'] != holder.pid or record['proc_start'] != holder.start_time\n"
                "            or record['submitting_session'] != claim_state.session_id(assignment.session)\n"
                "            or record.get('remote_host') != destination.host or record.get('cleanup_pending')):\n"
                "        return HanaClaimRefused('the exact claim is not adopted')\n"
                '    if stale_lifecycle:\n'
                "        return HanaClaimRefused('adoption evidence is stale: the Hana lifecycle has no active permit for this claim')\n"
            ),
        ),
    ),
    MoveSpec(
        'Hana release_assigned', 1,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_release_checks_journal_before_registration_and_target_lock',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '    if not execution_command_settled(controller.directory, execution):\n'
                "        return HanaClaimReleaseRefused('The Hana command settlement is unconfirmed')\n"
                '    target = target_config.configured_ssh_target(destination.target)\n'
                '    transport = read_execution_transport(target)\n'
            ),
            (
                '    target = target_config.configured_ssh_target(destination.target)\n'
                '    transport = read_execution_transport(target)\n'
                '    if not execution_command_settled(controller.directory, execution):\n'
                "        return HanaClaimReleaseRefused('The Hana command settlement is unconfirmed')\n"
            ),
        ),
    ),
    MoveSpec(
        'Hana release_assigned', 2,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_release_reads_transport_after_the_settled_journal',
        'scripts/aws_target/hana_placement_adapter.py',
        CannotMove('The assignment guard checks the transport returned by this read.'),
    ),
    MoveSpec(
        'Hana release_assigned', 3,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_release_refuses_changed_host_before_locking_or_deleting',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '    if (not isinstance(transport, HanaControlTransport) or destination.host != transport.host\n'
                '            or transport.settings.resolve() != controller.workload_path.resolve()):\n'
                "        return HanaClaimReleaseRefused('The assigned Hana transport differs from the lifecycle controller')\n"
                '    paths = claim_state.state_paths(destination.target)\n'
            ),
            (
                '    paths = claim_state.state_paths(destination.target)\n'
                '    if (not isinstance(transport, HanaControlTransport) or destination.host != transport.host\n'
                '            or transport.settings.resolve() != controller.workload_path.resolve()):\n'
                "        return HanaClaimReleaseRefused('The assigned Hana transport differs from the lifecycle controller')\n"
            ),
        ),
    ),
    MoveSpec(
        'Hana release_assigned', 4,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_release_resolves_registration_again_before_locking',
        'scripts/aws_target/hana_placement_adapter.py',
        CannotMove('The state lock uses the paths returned by this read.'),
    ),
    MoveSpec(
        'Hana release_assigned', 5,
        'scripts.aws_target.test_step_one_rows.HanaClaimRows.test_release_reads_the_claim_under_state_lock',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                "        return HanaClaimReleaseRefused('The assigned Hana transport differs from the lifecycle controller')\n"
                '    paths = claim_state.state_paths(destination.target)\n'
                '    with claim_state.locked(paths.lock):\n'
                '        held = claim_state.read_claims(paths)\n'
            ),
            (
                "        return HanaClaimReleaseRefused('The assigned Hana transport differs from the lifecycle controller')\n"
                '    paths = claim_state.state_paths(destination.target)\n'
                '    held = claim_state.read_claims(paths)\n'
                '    with claim_state.locked(paths.lock):\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana release_assigned', 6,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_release_claim_read_failure_precedes_lifecycle_changes',
        'scripts/aws_target/hana_placement_adapter.py',
        CannotMove('The mismatch exit uses the exact matches from this read.'),
    ),
    MoveSpec(
        'Hana release_assigned', 7,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_wrong_release_holder_preserves_target_and_lifecycle_records',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                "        if held and not matching and any(claim.record['claim_id'] == execution for claim in held):\n"
                "            return HanaClaimReleaseRefused('The local Hana claim differs from the assignment or holder')\n"
                '        return _release_claims(controller, execution, matching)\n'
            ),
            (
                '        released = _release_claims(controller, execution, matching)\n'
                "        if held and not matching and any(claim.record['claim_id'] == execution for claim in held):\n"
                "            return HanaClaimReleaseRefused('The local Hana claim differs from the assignment or holder')\n"
                '        return released\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana release_assigned', 8,
        'scripts.aws_target.test_step_one_rows.HanaClaimRows.test_release_saves_lifecycle_and_deletes_only_the_matching_claim',
        'scripts/aws_target/hana_placement_adapter.py',
        CannotMove('The helper returns the final release result.'),
    ),
    MoveSpec(
        'Hana recover_assigned_execution', 1,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_recovery_checks_the_live_holder_before_resolving_claim_paths',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '    if holder.host != store.host_name() or not _holder_ended(holder.pid, holder.start_time):\n'
                "        return HanaSettlementPending('The Hana claim holder has not ended')\n"
                '    reference = placement.assigned_claim_reference(assignment)\n'
                '    paths = claim_state.state_paths(reference.target)\n'
            ),
            (
                '    reference = placement.assigned_claim_reference(assignment)\n'
                '    paths = claim_state.state_paths(reference.target)\n'
                '    if holder.host != store.host_name() or not _holder_ended(holder.pid, holder.start_time):\n'
                "        return HanaSettlementPending('The Hana claim holder has not ended')\n"
            ),
        ),
    ),
    MoveSpec(
        'Hana recover_assigned_execution', 2,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_recovery_resolves_target_before_locking',
        'scripts/aws_target/hana_placement_adapter.py',
        CannotMove('The lock path depends on the assigned target paths.'),
    ),
    MoveSpec(
        'Hana recover_assigned_execution', 3,
        'scripts.aws_target.test_step_one_rows.HanaClaimRows.test_recovery_reads_target_claims_under_state_lock',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '    with claim_state.locked(paths.lock):\n'
                "        claims = tuple(claim for claim in claim_state.read_claims(paths) if claim.record['claim_id'] == reference.claim_id)\n"
            ),
            (
                "    claims = tuple(claim for claim in claim_state.read_claims(paths) if claim.record['claim_id'] == reference.claim_id)\n"
                '    with claim_state.locked(paths.lock):\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana recover_assigned_execution', 4,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_recovery_refuses_a_changed_target_claim_before_controller_lock',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '    with claim_state.locked(paths.lock):\n'
                "        claims = tuple(claim for claim in claim_state.read_claims(paths) if claim.record['claim_id'] == reference.claim_id)\n"
                '        if claims:\n'
                '            claim = claims[0]\n'
                '            if (len(claims) != 1 or not _matches_assigned_claim(claim, assignment, holder)\n'
                "                    or claim.record.get('remote_host') != assignment.destination.host):\n"
                "                return HanaSettlementPending('The Hana claim differs from the assignment or holder')\n"
                "            generation: str | placement.NoProviderClaim = claim.record.get('instance_generation', '')\n"
                '            release: Callable[[], HanaClaimRelease] = partial(release_assigned, assignment, holder, controller)\n'
                '        else:\n'
                '            snapshot = controller.inspect_for_settlement()\n'
            ),
            (
                '    with claim_state.locked(paths.lock):\n'
                '        snapshot = controller.inspect_for_settlement()\n'
                "        claims = tuple(claim for claim in claim_state.read_claims(paths) if claim.record['claim_id'] == reference.claim_id)\n"
                '        if claims:\n'
                '            claim = claims[0]\n'
                '            if (len(claims) != 1 or not _matches_assigned_claim(claim, assignment, holder)\n'
                "                    or claim.record.get('remote_host') != assignment.destination.host):\n"
                "                return HanaSettlementPending('The Hana claim differs from the assignment or holder')\n"
                "            generation: str | placement.NoProviderClaim = claim.record.get('instance_generation', '')\n"
                '            release: Callable[[], HanaClaimRelease] = partial(release_assigned, assignment, holder, controller)\n'
                '        else:\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana recover_assigned_execution', 5,
        'scripts.aws_target.test_step_one_rows.HanaClaimRows.test_recovery_without_claim_reads_lifecycle_under_controller_lock',
        'scripts/aws_target/hana_placement_adapter.py',
        CannotMove('The lifecycle refusal uses the observation returned by the inspection.'),
    ),
    MoveSpec(
        'Hana recover_assigned_execution', 6,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_recovery_retains_a_lifecycle_claim_before_attempt_lock',
        'scripts/aws_target/hana_placement_adapter.py',
        CannotMove('The replay needs the confirmed generation and release action that this branch selects.'),
    ),
    MoveSpec(
        'Hana recover_assigned_execution', 7,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_recovery_reads_journal_after_releasing_target_lock',
        'scripts/aws_target/hana_placement_adapter.py',
        CannotMove('The attempt lock uses the request and exact identity decoded from the journal.'),
    ),
    MoveSpec(
        'Hana recover_assigned_execution', 8,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_settled_command_recovery_takes_the_exact_attempt_lock',
        'scripts/aws_target/hana_execution.py',
        Replacement(
            (
                '    with _journal_lock(directory, execution):\n'
                '        row = _read_journal(directory, execution)\n'
            ),
            (
                '    row = _read_journal(directory, execution)\n'
                '    with _journal_lock(directory, execution):\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana recover_assigned_execution', 9,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_recovery_refuses_journal_changed_under_attempt_lock',
        'scripts/aws_target/hana_execution.py',
        Replacement(
            (
                '        row = _read_journal(directory, execution)\n'
                "        if row['command_settled'] is not True or _journal_request(row) != request:\n"
                "            return HanaSettlementPending('The Hana journal has no exact command settlement')\n"
                '        settled = _settled_dispatch(row)\n'
                "        if row['phase'] != 'settled':\n"
                "            row['phase'] = 'settled'\n"
                '            _save_journal(directory, execution, row)\n'
                '        return settled\n'
            ),
            (
                '        row = _read_journal(directory, execution)\n'
                "        if row['phase'] != 'settled':\n"
                "            row['phase'] = 'settled'\n"
                '            _save_journal(directory, execution, row)\n'
                "        if row['command_settled'] is not True or _journal_request(row) != request:\n"
                "            return HanaSettlementPending('The Hana journal has no exact command settlement')\n"
                '        return _settled_dispatch(row)\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana recover_assigned_execution', 10,
        'scripts.aws_target.test_hana_placement.HanaPlacementTests.test_recovery_saves_settled_phase_once_and_returns_terminal_result',
        'scripts/aws_target/hana_execution.py',
        Replacement(
            (
                "        if row['phase'] != 'settled':\n"
                "            row['phase'] = 'settled'\n"
                '            _save_journal(directory, execution, row)\n'
                '        return settled\n'
            ),
            (
                "    if row['phase'] != 'settled':\n"
                "        row['phase'] = 'settled'\n"
                '        _save_journal(directory, execution, row)\n'
                '    return settled\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana recover_assigned_execution', 11,
        'scripts.aws_target.test_step_one_rows.HanaClaimRows.test_recovery_checks_observation_and_the_exact_boot',
        'scripts/aws_target/hana_execution.py',
        CannotMove('This path completes the recovery or returns a pending result.'),
    ),
    MoveSpec(
        'GPU gpu_claim_pending', 1,
        'scripts.aws_target.test_step_one_rows.HanaClaimRows.test_gpu_claim_pending_reads_the_registered_target_and_exact_claim',
        'scripts/aws_target/hana_placement_adapter.py',
        CannotMove('The claim check returns the final result.'),
    ),
    MoveSpec(
        'GPU run_gpu_assignment', 7,
        'scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_gpu_changed_source_refuses_before_capture_and_target_lock',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '        if treekey.tree_key(str(repo)) != assignment.source_key.key:\n'
                '            source_changed = True\n'
                "            raise ValueError('The caller source changed before capture')\n"
                '        commit = copies.capture_source(repo)\n'
            ),
            (
                '        commit = copies.capture_source(repo)\n'
                '        if treekey.tree_key(str(repo)) != assignment.source_key.key:\n'
                '            source_changed = True\n'
                "            raise ValueError('The caller source changed before capture')\n"
            ),
        ),
    ),
    MoveSpec(
        'GPU run_gpu_assignment', 8,
        'scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_gpu_captures_a_commit_before_rechecking_the_caller_source',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '        commit = copies.capture_source(repo)\n'
                '        if treekey.tree_key(str(repo)) != assignment.source_key.key:\n'
                '            source_changed = True\n'
                "            raise ValueError('The caller source changed during capture')\n"
            ),
            (
                '        if treekey.tree_key(str(repo)) != assignment.source_key.key:\n'
                '            source_changed = True\n'
                "            raise ValueError('The caller source changed during capture')\n"
                '        commit = copies.capture_source(repo)\n'
            ),
        ),
    ),
    MoveSpec(
        'GPU run_gpu_assignment', 9,
        'scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_gpu_rechecks_source_after_capture_before_taking_target_lock',
        'scripts/aws_target/hana_placement_adapter.py',
        Replacement(
            (
                '        if treekey.tree_key(str(repo)) != assignment.source_key.key:\n'
                '            source_changed = True\n'
                "            raise ValueError('The caller source changed during capture')\n"
                '        with claim_state.locked(paths.lock):\n'
            ),
            (
                '        with claim_state.locked(paths.lock):\n'
                '            if treekey.tree_key(str(repo)) != assignment.source_key.key:\n'
                '                source_changed = True\n'
                "                raise ValueError('The caller source changed during capture')\n"
            ),
        ),
    ),
    MoveSpec(
        'Fixed placement candidates', 3,
        'scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_fixed_candidates_apply_explicit_settings_only_to_the_pin',
        'scripts/build_targets/build_targets.py',
        CannotMove('The remote candidate reader uses the selected settings and target.'),
    ),
    MoveSpec(
        'Fixed placement candidates', 11,
        'scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_fixed_ssh_candidate_resolves_state_after_reading_transport',
        'scripts/build_targets/build_targets.py',
        CannotMove('The scope reader needs the platform and path from the target state paths.'),
    ),
    MoveSpec(
        'Fixed placement candidates', 13,
        'scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_fixed_ssh_candidate_reads_host_before_local_exclusion',
        'scripts/build_targets/build_targets.py',
        Replacement(
            (
                '        host = configuration.text("host")\n'
                '        if isinstance(rule, NatedevOnly):\n'
                '            policy = placement.FixedExclusion(rule.reason)\n'
                '        elif (selection == ROUTED and target_config.uses_legacy_mac_layout(target.platform)\n'
                '                and isinstance(repository, eligibility.KnownRepository)\n'
                '                and kind in configuration.value(f"offload_exclude.{repository.name}",\n'
                '                                                eligibility.comma_values, default=set(), allow_blank=True)):\n'
                '            policy = placement.FixedExclusion("offload_exclude")\n'
                '        elif not mac_run_bypasses_repository_policy(target, kind):\n'
                '            answer = eligibility.configured_step_policy(configuration, target.platform, repository, repo_root, package, kind)\n'
                '            if isinstance(answer, eligibility.IneligibleMacStep):\n'
                '                policy = placement.FixedExclusion(answer.reason)\n'
            ),
            (
                '        if isinstance(rule, NatedevOnly):\n'
                '            policy = placement.FixedExclusion(rule.reason)\n'
                '        elif (selection == ROUTED and target_config.uses_legacy_mac_layout(target.platform)\n'
                '                and isinstance(repository, eligibility.KnownRepository)\n'
                '                and kind in configuration.value(f"offload_exclude.{repository.name}",\n'
                '                                                eligibility.comma_values, default=set(), allow_blank=True)):\n'
                '            policy = placement.FixedExclusion("offload_exclude")\n'
                '        elif not mac_run_bypasses_repository_policy(target, kind):\n'
                '            answer = eligibility.configured_step_policy(configuration, target.platform, repository, repo_root, package, kind)\n'
                '            if isinstance(answer, eligibility.IneligibleMacStep):\n'
                '                policy = placement.FixedExclusion(answer.reason)\n'
                '        host = configuration.text("host")\n'
            ),
        ),
    ),
    MoveSpec(
        'Fixed placement candidates', 15,
        'scripts.build_targets.test_step_one_rows.StepOneRows.test_fixed_remote_candidate_preserves_slots_and_configuration_faults',
        'scripts/build_targets/build_targets.py',
        CannotMove('The caller builds its ordered list from the returned candidate.'),
    ),
    MoveSpec(
        'Eligibility CLI', 1,
        'scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_probe_mark_output_resolves_repository_before_publication',
        'scripts/build_targets/build_targets.py',
        Replacement(
            (
                '        repository = eligibility.repository_identity(Path(args.repo_root))\n'
                '        marks: list[str] = []\n'
                '        for target in read_targets():\n'
            ),
            (
                '        registered = read_targets()\n'
                '        repository = eligibility.repository_identity(Path(args.repo_root))\n'
                '        marks: list[str] = []\n'
                '        for target in registered:\n'
            ),
        ),
    ),
    MoveSpec(
        'Eligibility CLI', 2,
        'scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_probe_mark_output_resolves_target_paths_before_publication',
        'scripts/build_targets/build_targets.py',
        CannotMove('The output file uses the list of marks from these state reads.'),
    ),
    MoveSpec(
        'Eligibility CLI', 3,
        'scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_eligibility_publishes_both_files_before_the_pinned_result',
        'scripts/build_targets/build_targets.py',
        Replacement(
            (
                '    from scripts.lib.atomic_file import write_text_atomic\n'
                '    if args.probe_marks_file:\n'
                '        from scripts.mac_test import eligibility\n'
                '\n'
                '        repository = eligibility.repository_identity(Path(args.repo_root))\n'
                '        marks: list[str] = []\n'
                '        for target in read_targets():\n'
                '            if isinstance(target, SshTarget):\n'
                '                marks.append(str(eligibility.state_directory(target.name) / "failed_probe"))\n'
                '                if isinstance(repository, eligibility.KnownRepository):\n'
                '                    marks.append(str(eligibility.linux_version_decline_path(target.name, repository.name)))\n'
                '        write_text_atomic(Path(args.probe_marks_file), "".join(path + "\\n" for path in marks))\n'
                '    if args.remote_kinds_file:\n'
                '        from scripts.mac_test import eligibility\n'
                '\n'
                '        write_text_atomic(Path(args.remote_kinds_file), "".join(\n'
                '            f"{remote_verb(cast(StepKind, step))}\\t{step}\\n"\n'
                '            for step in eligibility.remote_step_kinds(args.kind)))\n'
                '    routing = LocalRequired(args.local_reason) if args.local_reason else ANY_ELIGIBLE_TARGET\n'
                '    if args.target:\n'
                '        return command_pinned_eligible(args, routing)\n'
                '    if args.kind:\n'
                '        return command_kind_eligible(Path(args.repo_root).resolve(), args.package, cast(StepKind, args.kind), routing, mac_only=args.mac_only, new_step=args.new_step)\n'
                '    return command_eligible(Path(args.repo_root).resolve(), args.package, routing)\n'
            ),
            (
                '    from scripts.lib.atomic_file import write_text_atomic\n'
                '\n'
                '    routing = LocalRequired(args.local_reason) if args.local_reason else ANY_ELIGIBLE_TARGET\n'
                '    if args.target:\n'
                '        status = command_pinned_eligible(args, routing)\n'
                '    elif args.kind:\n'
                '        status = command_kind_eligible(Path(args.repo_root).resolve(), args.package,\n'
                '            cast(StepKind, args.kind), routing, mac_only=args.mac_only, new_step=args.new_step)\n'
                '    else:\n'
                '        status = command_eligible(Path(args.repo_root).resolve(), args.package, routing)\n'
                '    if args.probe_marks_file:\n'
                '        from scripts.mac_test import eligibility\n'
                '\n'
                '        repository = eligibility.repository_identity(Path(args.repo_root))\n'
                '        marks: list[str] = []\n'
                '        for target in read_targets():\n'
                '            if isinstance(target, SshTarget):\n'
                '                marks.append(str(eligibility.state_directory(target.name) / "failed_probe"))\n'
                '                if isinstance(repository, eligibility.KnownRepository):\n'
                '                    marks.append(str(eligibility.linux_version_decline_path(target.name, repository.name)))\n'
                '        write_text_atomic(Path(args.probe_marks_file), "".join(path + "\\n" for path in marks))\n'
                '    if args.remote_kinds_file:\n'
                '        from scripts.mac_test import eligibility\n'
                '\n'
                '        write_text_atomic(Path(args.remote_kinds_file), "".join(\n'
                '            f"{remote_verb(cast(StepKind, step))}\\t{step}\\n"\n'
                '            for step in eligibility.remote_step_kinds(args.kind)))\n'
                '    return status\n'
            ),
        ),
    ),
    MoveSpec(
        'Eligibility CLI', 4,
        'scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_eligibility_selects_pin_before_kind_and_kind_before_basic',
        'scripts/build_targets/build_targets.py',
        CannotMove('The CLI dispatch in this row selects the pinned branch that contains the next row.'),
    ),
    MoveSpec(
        'Eligibility CLI', 5,
        'scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_pinned_natedev_uses_local_registration_and_skips_ssh',
        'scripts/build_targets/build_targets.py',
        Replacement(
            (
                '        if args.target == "natedev":\n'
                '            local = local_target()\n'
                '            print("natedev_only pinned to natedev")\n'
                '            print_eligible_target(EligibleTarget(local))\n'
                '            return 0\n'
                '        target = target_config.configured_ssh_target(args.target)\n'
            ),
            (
                '        target = target_config.configured_ssh_target(args.target)\n'
                '        if args.target == "natedev":\n'
                '            local = local_target()\n'
                '            print("natedev_only pinned to natedev")\n'
                '            print_eligible_target(EligibleTarget(local))\n'
                '            return 0\n'
            ),
        ),
    ),
    MoveSpec(
        'Basic eligibility', 2,
        'scripts.build_targets.test_targets.EligibilityTests.test_linux_only_registry_skips_repository_policy',
        'scripts/build_targets/targets.py',
        Replacement(
            (
                '    if all(target.platform == "linux" for target in configured):\n'
                '        return tuple(EligibleTarget(target) for target in configured)\n'
                '    return mac_policy_eligibility(repo_root, package, routing, configured)\n'
            ),
            (
                '    result = mac_policy_eligibility(repo_root, package, routing, configured)\n'
                '    if all(target.platform == "linux" for target in configured):\n'
                '        return tuple(EligibleTarget(target) for target in configured)\n'
                '    return result\n'
            ),
        ),
    ),
    MoveSpec(
        'Basic eligibility', 3,
        'scripts.build_targets.test_targets.EligibilityTests.test_mixed_registry_resolves_repository_once_before_reading_mac_policy',
        'scripts/build_targets/targets.py',
        CannotMove('The target loop uses the repository identity to exclude unknown Mac repositories.'),
    ),
    MoveSpec(
        'Basic eligibility', 6,
        'scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_basic_eligibility_reports_registry_error_without_rows',
        'scripts/build_targets/build_targets.py',
        CannotMove('The failure handler has no eligibility results to print.'),
    ),
    MoveSpec(
        'Basic eligibility', 7,
        'scripts.build_targets.test_step_one_rows.StepOneRows.test_basic_eligibility_prints_each_registered_target',
        'scripts/build_targets/build_targets.py',
        CannotMove('The CLI returns after it prints the results.'),
    ),
    MoveSpec(
        'Target registry and settings helpers', 2,
        'scripts.build_targets.test_step_one_rows.StepOneRows.test_registry_reads_pinned_names_only_for_a_missing_selection',
        'scripts/build_targets/target_config.py',
        CannotMove('The target reader uses the name selected by this registry lookup.'),
    ),
    MoveSpec(
        'Target registry and settings helpers', 3,
        'scripts.build_targets.test_step_one_rows.StepOneRows.test_registry_validates_name_and_reads_local_kind_and_platform',
        'scripts/build_targets/target_config.py',
        Replacement(
            (
                '    kind = _registry_value(config, f"kind.{name}", _target_kind, purpose)\n'
                '    if kind == "local":\n'
                '        return LocalTarget(name, _registry_value(config, f"platform.{name}", _target_platform, purpose))\n'
                '    key = f"settings.{name}"\n'
                '    settings = _registry_value(config, key, lambda value: _settings_path(value, config.source), purpose)\n'
                '    if purpose is RegistryRead.REQUIRE_SETTINGS_FILES and not settings.is_file():\n'
                '        raise ConfigError(f"{key}: settings file does not exist: {settings}")\n'
            ),
            (
                '    key = f"settings.{name}"\n'
                '    kind = _registry_value(config, f"kind.{name}", _target_kind, purpose)\n'
                '    settings = _registry_value(config, key, lambda value: _settings_path(value, config.source), purpose)\n'
                '    if kind == "local":\n'
                '        return LocalTarget(name, _registry_value(config, f"platform.{name}", _target_platform, purpose))\n'
                '    if purpose is RegistryRead.REQUIRE_SETTINGS_FILES and not settings.is_file():\n'
                '        raise ConfigError(f"{key}: settings file does not exist: {settings}")\n'
            ),
        ),
    ),
    MoveSpec(
        'Target registry and settings helpers', 4,
        'scripts.build_targets.test_step_one_rows.StepOneRows.test_full_registry_read_stats_the_relative_settings_path',
        'scripts/build_targets/target_config.py',
        Replacement(
            (
                '    if purpose is RegistryRead.REQUIRE_SETTINGS_FILES and not settings.is_file():\n'
                '        raise ConfigError(f"{key}: settings file does not exist: {settings}")\n'
                '    if kind == "scaler":\n'
                '        return ScalerTarget(name, settings)\n'
                '    if name == "aws" or settings.name == "aws_target.conf":\n'
                '        raise ConfigError("The permanent AWS builder was removed; use cloud gates")\n'
                '    return SshTarget(name, _registry_value(config, f"platform.{name}", _target_platform, purpose), settings)\n'
            ),
            (
                '    scaler = kind == "scaler"\n'
                '    if not scaler and (name == "aws" or settings.name == "aws_target.conf"):\n'
                '        raise ConfigError("The permanent AWS builder was removed; use cloud gates")\n'
                '    if purpose is RegistryRead.REQUIRE_SETTINGS_FILES and not settings.is_file():\n'
                '        raise ConfigError(f"{key}: settings file does not exist: {settings}")\n'
                '    if scaler:\n'
                '        return ScalerTarget(name, settings)\n'
                '    return SshTarget(name, _registry_value(config, f"platform.{name}", _target_platform, purpose), settings)\n'
            ),
        ),
    ),
    MoveSpec(
        'Target registry and settings helpers', 5,
        'scripts.build_targets.test_step_one_rows.StepOneRows.test_registry_skips_removed_aws_only_when_unselected',
        'scripts/build_targets/target_config.py',
        CannotMove('The selected SSH check needs the type and settings from the registered row.'),
    ),
    MoveSpec(
        'Target registry and settings helpers', 7,
        'scripts.mac_test.test_step_one_rows.StepOneRows.test_guest_target_reads_kind_platform_and_settings',
        'scripts/mac_test/eligibility.py',
        Replacement(
            (
                '    target = target or "mac"\n'
                '    if target != "mac":\n'
                '        _ = configured_ssh_target(target)\n'
                '    return ssh_target_state_directory(target)\n'
            ),
            (
                '    target = target or "mac"\n'
                '    directory = ssh_target_state_directory(target)\n'
                '    if target != "mac":\n'
                '        _ = configured_ssh_target(target)\n'
                '    return directory\n'
            ),
        ),
    ),
    MoveSpec(
        'Target registry and settings helpers', 11,
        'scripts.mac_test.test_step_one_rows.StepOneRows.test_probe_settings_read_wait_before_connection_keys',
        'scripts/mac_test/eligibility.py',
        CannotMove('The probe settings getter returns to the caller. This entry ends with the selected timeout read.'),
    ),
    MoveSpec(
        'Configuration reading and recovery', 2,
        'scripts.lib.test_conf.ConfTests.test_valid_host_value_and_default_skip_warning_and_history',
        'scripts/lib/conf.py',
        CannotMove('The invalid-value exit uses the reason from conversion of the current value.'),
    ),
    MoveSpec(
        'Configuration reading and recovery', 3,
        'scripts.lib.test_conf.ConfTests.test_invalid_value_without_recovery_skips_warning_and_history',
        'scripts/lib/conf.py',
        Replacement(
            (
                '        if not recover_invalid and not repository_allowed:\n'
                '            return UnavailableValue(reason)\n'
                '        if repository_allowed and self.repository_allowed and isinstance(self.file, str):\n'
                '            repository = _repository_path(self.file)\n'
                '            if repository != self.source:\n'
                '                try:\n'
                '                    value, _ = read_key(_read_settings(repository.read_text(encoding="utf-8"), repository))\n'
                '                    return RecoveredValue(value, reason)\n'
                '                except (OSError, UnicodeError, ValueError, ArithmeticError):\n'
                '                    pass\n'
            ),
            (
                '        if repository_allowed and self.repository_allowed and isinstance(self.file, str):\n'
                '            repository = _repository_path(self.file)\n'
                '            if repository != self.source:\n'
                '                try:\n'
                '                    value, _ = read_key(_read_settings(repository.read_text(encoding="utf-8"), repository))\n'
                '                    return RecoveredValue(value, reason)\n'
                '                except (OSError, UnicodeError, ValueError, ArithmeticError):\n'
                '                    pass\n'
                '        if not recover_invalid and not repository_allowed:\n'
                '            return UnavailableValue(reason)\n'
            ),
        ),
    ),
    MoveSpec(
        'Configuration reading and recovery', 8,
        'scripts.lib.test_step_one_rows.StepOneRows.test_unavailable_key_raises',
        'scripts/lib/conf.py',
        CannotMove('The unavailable value raises on the single-key path. Whole-file recovery belongs to a different API.'),
    ),
    MoveSpec(
        'Configuration reading and recovery', 9,
        'scripts.lib.test_step_one_rows.StepOneRows.test_unreadable_map_recovers_the_whole_file',
        'scripts/lib/conf.py',
        CannotMove('The repository return needs the recovered settings map.'),
    ),
    MoveSpec(
        'Configuration reading and recovery', 10,
        'scripts.lib.test_step_one_rows.StepOneRows.test_missing_named_map_uses_repository_before_history',
        'scripts/lib/conf.py',
        Replacement(
            (
                '        if fault.missing and self.repository_allowed and isinstance(self.file, str):\n'
                '            try:\n'
                '                repository = _repository_path(self.file)\n'
                '                return _read_settings(repository.read_text(encoding="utf-8"), repository)\n'
                '            except (OSError, UnicodeError):\n'
                '                pass\n'
                '        for contents in _committed_files(self.source):\n'
                '            _warning(f"warning: {self.source}: keys: {fault.reason}")\n'
                '            return _read_settings(contents, self.source)\n'
            ),
            (
                '        committed = next(iter(_committed_files(self.source)), None)\n'
                '        if fault.missing and self.repository_allowed and isinstance(self.file, str):\n'
                '            try:\n'
                '                repository = _repository_path(self.file)\n'
                '                return _read_settings(repository.read_text(encoding="utf-8"), repository)\n'
                '            except (OSError, UnicodeError):\n'
                '                pass\n'
                '        if committed is not None:\n'
                '            _warning(f"warning: {self.source}: keys: {fault.reason}")\n'
                '            return _read_settings(committed, self.source)\n'
            ),
        ),
    ),
    MoveSpec(
        'Run identity and process helpers', 3,
        'scripts.build_queue.test_mac_run.MacRunTests.test_mac_identity_walks_git_link_and_commondir_before_reading_origin',
        'scripts/buildlog/repository.py',
        CannotMove('The source lookup uses the common Git directory found in this step.'),
    ),
    MoveSpec(
        'Run identity and process helpers', 5,
        'scripts.build_queue.test_mac_run.MacRunTests.test_linux_claim_scope_keeps_source_name_without_source_config',
        'scripts/mac_test/eligibility.py',
        CannotMove('The repository key lookup needs the source path and its configuration check.'),
    ),
    MoveSpec(
        'Run identity and process helpers', 6,
        'scripts.build_queue.test_mac_run.MacRunTests.test_repository_key_reads_origin_before_falling_back_to_root_commit',
        'scripts/buildlog/repository.py',
        CannotMove('The native mirror lookup uses a different entry point and follows its own origin.'),
    ),
    MoveSpec(
        'Run identity and process helpers', 13,
        'scripts.lib.test_step_one_rows.StepOneRows.test_process_deadline_and_invalid_pid_skip_reads',
        'scripts/lib/process_start.py',
        Replacement(
            (
                '    timeout = ps_read_timeout(budget)\n'
                '    if timeout <= 0:\n'
                '        return Unreadable("the process read reached its deadline")\n'
                '    if sys.platform == "darwin":\n'
                '        if pid <= 0:\n'
                '            return Unreadable("invalid process id")\n'
                '        try:\n'
                '            result = subprocess.run(\n'
                '                ["ps", "-p", str(pid), "-o", "lstart=", "-o", "stat="],\n'
                '                capture_output=True, text=True, timeout=timeout, check=False,\n'
                '                env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})\n'
                '        except (OSError, UnicodeError, subprocess.SubprocessError) as error:\n'
                '            return Unreadable(str(error))\n'
            ),
            (
                '    timeout = ps_read_timeout(budget)\n'
                '    if sys.platform == "darwin":\n'
                '        try:\n'
                '            result = subprocess.run(\n'
                '                ["ps", "-p", str(pid), "-o", "lstart=", "-o", "stat="],\n'
                '                capture_output=True, text=True, timeout=max(timeout, 0.01), check=False,\n'
                '                env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})\n'
                '        except (OSError, UnicodeError, subprocess.SubprocessError) as error:\n'
                '            return Unreadable(str(error))\n'
                '        if timeout <= 0:\n'
                '            return Unreadable("the process read reached its deadline")\n'
                '        if pid <= 0:\n'
                '            return Unreadable("invalid process id")\n'
            ),
        ),
    ),
    MoveSpec(
        'Run identity and process helpers', 14,
        'scripts.lib.test_step_one_rows.StepOneRows.test_macos_process_read_decodes_ps_rows',
        'scripts/lib/process_start.py',
        CannotMove('macOS uses ps. Linux uses proc state on a different path.'),
    ),
    MoveSpec(
        'Run identity and process helpers', 15,
        'scripts.lib.test_step_one_rows.StepOneRows.test_linux_process_read_uses_the_selected_proc_root',
        'scripts/lib/process_start.py',
        CannotMove('The proc read returns the final process state.'),
    ),
    MoveSpec(
        'Hana image check', 3,
        'scripts.aws_target.test_step_one_rows.HanaImageRows.test_image_reads_workload_only_for_a_path_and_selects_host_keys',
        'scripts/aws_target/hana_render.py',
        Replacement(
            (
                '    workload, settings = _workload(configuration)\n'
                '    alias = guest_host_name(settings)\n'
                '    image_config = resolved_config_text(settings, HANA_IMAGE_KEYS, alias)\n'
                '    parsed = _resolved_read(workload.source, image_config, workload)\n'
                "    targets = checkout / 'config/build_targets.conf'\n"
                "    command_config = resolved_config_text(conf.settings(targets.read_text(encoding='utf-8')),\n"
                '                                          (COMMAND_TIMEOUT_KEY,), alias)\n'
            ),
            (
                "    targets = checkout / 'config/build_targets.conf'\n"
                "    command_settings = conf.settings(targets.read_text(encoding='utf-8'))\n"
                '    workload, settings = _workload(configuration)\n'
                '    alias = guest_host_name(settings)\n'
                '    image_config = resolved_config_text(settings, HANA_IMAGE_KEYS, alias)\n'
                '    parsed = _resolved_read(workload.source, image_config, workload)\n'
                '    command_config = resolved_config_text(command_settings,\n'
                '        (COMMAND_TIMEOUT_KEY,), alias)\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana image check', 4,
        'scripts.aws_target.test_step_one_rows.HanaImageRows.test_image_reads_the_checkout_command_timeout',
        'scripts/aws_target/hana_render.py',
        Replacement(
            (
                "    targets = checkout / 'config/build_targets.conf'\n"
                "    command_config = resolved_config_text(conf.settings(targets.read_text(encoding='utf-8')),\n"
                '                                          (COMMAND_TIMEOUT_KEY,), alias)\n'
                '    command_timeout = _resolved_read(targets, command_config, workload).value(\n'
                '        COMMAND_TIMEOUT_KEY, float, recover_invalid=False)\n'
                "    folders = checkout / 'config/build_folders.conf'\n"
                '    slot_config = conf.settings(resolved_config_text(\n'
                "        conf.settings(folders.read_text(encoding='utf-8')), COPY_POLICY_KEYS, alias))\n"
                '    root_setting = slot_config[hana_payload.BUILD_ROOT_KEY]\n'
                '    root = Path(root_setting.value)\n'
                "    if root_setting.value.startswith('~/'):\n"
                "        root = hana_guest.RUNNER_HOME / root.relative_to('~')\n"
                "    if not root.is_absolute() or '..' in root.parts:\n"
                "        raise ValueError(f'{folders}: The Hana build root must resolve to an absolute path.')\n"
                '    slot_config[hana_payload.BUILD_ROOT_KEY] = replace(root_setting, value=str(root))\n'
                '    slot_config_text = config_text(slot_config)\n'
                '    slot_policy = _resolved_read(folders, slot_config_text, workload)\n'
                '    wait_key, retry_key = SLOT_PROBE_KEYS\n'
                '    wait = slot_policy.value(wait_key, conf.decimal, recover_invalid=False)\n'
                '    retry = slot_policy.value(retry_key, conf.decimal, recover_invalid=False)\n'
                '    if wait < 0:\n'
                "        raise ValueError(f'{folders}: {wait_key} must be nonnegative.')\n"
                '    if float(retry) <= 0:\n'
                "        raise ValueError(f'{folders}: {retry_key} must be positive.')\n"
            ),
            (
                "    folders = checkout / 'config/build_folders.conf'\n"
                '    slot_config = conf.settings(resolved_config_text(\n'
                "        conf.settings(folders.read_text(encoding='utf-8')), COPY_POLICY_KEYS, alias))\n"
                '    root_setting = slot_config[hana_payload.BUILD_ROOT_KEY]\n'
                '    root = Path(root_setting.value)\n'
                "    if root_setting.value.startswith('~/'):\n"
                "        root = hana_guest.RUNNER_HOME / root.relative_to('~')\n"
                "    if not root.is_absolute() or '..' in root.parts:\n"
                "        raise ValueError(f'{folders}: The Hana build root must resolve to an absolute path.')\n"
                '    slot_config[hana_payload.BUILD_ROOT_KEY] = replace(root_setting, value=str(root))\n'
                '    slot_config_text = config_text(slot_config)\n'
                '    slot_policy = _resolved_read(folders, slot_config_text, workload)\n'
                '    wait_key, retry_key = SLOT_PROBE_KEYS\n'
                '    wait = slot_policy.value(wait_key, conf.decimal, recover_invalid=False)\n'
                '    retry = slot_policy.value(retry_key, conf.decimal, recover_invalid=False)\n'
                '    if wait < 0:\n'
                "        raise ValueError(f'{folders}: {wait_key} must be nonnegative.')\n"
                '    if float(retry) <= 0:\n'
                "        raise ValueError(f'{folders}: {retry_key} must be positive.')\n"
                "    targets = checkout / 'config/build_targets.conf'\n"
                "    command_config = resolved_config_text(conf.settings(targets.read_text(encoding='utf-8')),\n"
                '                                          (COMMAND_TIMEOUT_KEY,), alias)\n'
                '    command_timeout = _resolved_read(targets, command_config, workload).value(\n'
                '        COMMAND_TIMEOUT_KEY, float, recover_invalid=False)\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana image check', 5,
        'scripts.aws_target.test_step_one_rows.HanaImageRows.test_image_reads_and_validates_the_build_folder_values',
        'scripts/aws_target/hana_render.py',
        Replacement(
            (
                "    folders = checkout / 'config/build_folders.conf'\n"
                '    slot_config = conf.settings(resolved_config_text(\n'
                "        conf.settings(folders.read_text(encoding='utf-8')), COPY_POLICY_KEYS, alias))\n"
                '    root_setting = slot_config[hana_payload.BUILD_ROOT_KEY]\n'
                '    root = Path(root_setting.value)\n'
                "    if root_setting.value.startswith('~/'):\n"
                "        root = hana_guest.RUNNER_HOME / root.relative_to('~')\n"
                "    if not root.is_absolute() or '..' in root.parts:\n"
                "        raise ValueError(f'{folders}: The Hana build root must resolve to an absolute path.')\n"
                '    slot_config[hana_payload.BUILD_ROOT_KEY] = replace(root_setting, value=str(root))\n'
                '    slot_config_text = config_text(slot_config)\n'
                '    slot_policy = _resolved_read(folders, slot_config_text, workload)\n'
                '    wait_key, retry_key = SLOT_PROBE_KEYS\n'
                '    wait = slot_policy.value(wait_key, conf.decimal, recover_invalid=False)\n'
                '    retry = slot_policy.value(retry_key, conf.decimal, recover_invalid=False)\n'
                '    if wait < 0:\n'
                "        raise ValueError(f'{folders}: {wait_key} must be nonnegative.')\n"
                '    if float(retry) <= 0:\n'
                "        raise ValueError(f'{folders}: {retry_key} must be positive.')\n"
                '    control = (*hana_guest.render_files(hana_guest.read_settings(parsed, recover_invalid=False), device=device),\n'
                '               *hana_receiver.render_files(hana_receiver.read_settings(parsed, command_timeout_s=command_timeout)))\n'
            ),
            (
                '    control = (*hana_guest.render_files(hana_guest.read_settings(parsed, recover_invalid=False), device=device),\n'
                '               *hana_receiver.render_files(hana_receiver.read_settings(parsed, command_timeout_s=command_timeout)))\n'
                "    folders = checkout / 'config/build_folders.conf'\n"
                '    slot_config = conf.settings(resolved_config_text(\n'
                "        conf.settings(folders.read_text(encoding='utf-8')), COPY_POLICY_KEYS, alias))\n"
                '    root_setting = slot_config[hana_payload.BUILD_ROOT_KEY]\n'
                '    root = Path(root_setting.value)\n'
                "    if root_setting.value.startswith('~/'):\n"
                "        root = hana_guest.RUNNER_HOME / root.relative_to('~')\n"
                "    if not root.is_absolute() or '..' in root.parts:\n"
                "        raise ValueError(f'{folders}: The Hana build root must resolve to an absolute path.')\n"
                '    slot_config[hana_payload.BUILD_ROOT_KEY] = replace(root_setting, value=str(root))\n'
                '    slot_config_text = config_text(slot_config)\n'
                '    slot_policy = _resolved_read(folders, slot_config_text, workload)\n'
                '    wait_key, retry_key = SLOT_PROBE_KEYS\n'
                '    wait = slot_policy.value(wait_key, conf.decimal, recover_invalid=False)\n'
                '    retry = slot_policy.value(retry_key, conf.decimal, recover_invalid=False)\n'
                '    if wait < 0:\n'
                "        raise ValueError(f'{folders}: {wait_key} must be nonnegative.')\n"
                '    if float(retry) <= 0:\n'
                "        raise ValueError(f'{folders}: {retry_key} must be positive.')\n"
            ),
        ),
    ),
    MoveSpec(
        'Hana image check', 6,
        'scripts.aws_target.test_step_one_rows.HanaImageRows.test_image_renders_guard_and_receiver_settings',
        'scripts/aws_target/hana_render.py',
        Replacement(
            (
                '    control = (*hana_guest.render_files(hana_guest.read_settings(parsed, recover_invalid=False), device=device),\n'
                '               *hana_receiver.render_files(hana_receiver.read_settings(parsed, command_timeout_s=command_timeout)))\n'
                '    return (\n'
                '        *(RenderedGuestFile(Path(file.path.name), file.mode, file.content.encode()) for file in control),\n'
                "        *(RenderedGuestFile(Path('runtime') / file.path, file.mode, file.content)\n"
                '          for file in _listed_files(checkout, IMAGE_FILE_LIST)),\n'
                "        RenderedGuestFile(Path('runtime/config/build_folders.conf'), 0o644, slot_config_text.encode()),\n"
                '    )\n'
            ),
            (
                '    listed = _listed_files(checkout, IMAGE_FILE_LIST)\n'
                '    control = (*hana_guest.render_files(hana_guest.read_settings(parsed, recover_invalid=False), device=device),\n'
                '               *hana_receiver.render_files(hana_receiver.read_settings(parsed, command_timeout_s=command_timeout)))\n'
                '    return (\n'
                '        *(RenderedGuestFile(Path(file.path.name), file.mode, file.content.encode()) for file in control),\n'
                "        *(RenderedGuestFile(Path('runtime') / file.path, file.mode, file.content) for file in listed),\n"
                "        RenderedGuestFile(Path('runtime/config/build_folders.conf'), 0o644, slot_config_text.encode()),\n"
                '    )\n'
            ),
        ),
    ),
    MoveSpec(
        'Hana image check', 7,
        'scripts.aws_target.test_step_one_rows.HanaImageRows.test_image_reads_each_listed_source_and_rejects_invalid_entries',
        'scripts/aws_target/hana_render.py',
        CannotMove('The digest depends on the contents of the listed files.'),
    ),
    MoveSpec(
        'Hana image check', 8,
        'scripts.aws_target.test_step_one_rows.HanaImageRows.test_image_digest_comparison_refuses_changed_or_unreadable_inputs',
        'scripts/aws_target/hana_render.py',
        CannotMove('The digest comparison returns the final image result.'),
    ),
    MoveSpec(
        'Hana preview pricing helpers', 1,
        'scripts.aws_target.test_step_one_rows.HanaPricingRows.test_preview_reads_start_journal_only_for_closed_unobserved_compute',
        'scripts/aws_target/ledger.py',
        CannotMove('The projection uses the ledger and the closed exposure state retrieved by this read.'),
    ),
    MoveSpec(
        'Hana preview pricing helpers', 2,
        'scripts.aws_target.test_step_one_rows.HanaPricingRows.test_preview_uses_provisioned_type_for_in_memory_exposure',
        'scripts/aws_target/hana_spend.py',
        CannotMove('The account settings read is inside the decision helper, which receives the projected ledger.'),
    ),
    MoveSpec(
        'Hana preview pricing helpers', 6,
        'scripts.aws_target.test_step_one_rows.HanaPricingRows.test_pricing_reads_complete_days_before_returning_period_totals',
        'scripts/aws_target/ledger.py',
        CannotMove('The account limits use the usage and reserves computed in this row.'),
    ),
    MoveSpec(
        'Hana preview pricing helpers', 8,
        'scripts.aws_target.test_step_one_rows.HanaPricingRows.test_pricing_preview_reports_unavailable_input',
        'scripts/aws_target/ledger.py',
        CannotMove('The failure handler returns the final result.'),
    ),
    MoveSpec(
        'Remote mirror probe setup', 1,
        'scripts.copies.test_slot_order.MirrorLeaseOrderTests.test_remote_probe_marker_prevents_setup_worker',
        'scripts/copies/copies.py',
        CannotMove('The remote marker check decides whether to invoke the mirror setup command at all.'),
    ),
    MoveSpec(
        'Remote mirror probe setup', 2,
        'scripts.copies.test_slot_order.MirrorLeaseOrderTests.test_existing_remote_mirror_skips_local_lease_and_setup',
        'scripts/copies/copies.py',
        Replacement(
            (
                '    if tree.is_dir():\n'
                '        return\n'
                '    with local_mirror_lease(tree, "probe"):\n'
            ),
            (
                '    with local_mirror_lease(tree, "probe"):\n'
                '        if tree.is_dir():\n'
                '            return\n'
            ),
        ),
    ),
    MoveSpec(
        'Remote mirror probe setup', 3,
        'scripts.copies.test_step_one_rows.StepOneRows.test_probe_setup_takes_and_releases_the_mirror_lease',
        'scripts/copies/copies.py',
        CannotMove('The local mirror lease creates the folder that the metadata writer uses.'),
    ),
    MoveSpec(
        'Remote mirror probe setup', 4,
        'scripts.copies.test_step_one_rows.StepOneRows.test_probe_setup_publishes_copy_metadata',
        'scripts/copies/copies.py',
        CannotMove('The metadata publication is the last step of probe setup.'),
    ),
    MoveSpec(
        'Interrupted Mac claim replacement sweep', 1,
        'scripts.build_queue.test_mac_run.MacRunTests.test_replacement_sweep_skips_linux_state_without_reading_owners',
        'scripts/mac_test/claim_state.py',
        Replacement(
            (
                '    if paths.platform != "macos":\n'
                '        return claims, set()\n'
                '    retired: set[Path] = set()\n'
                '    retained: set[Path] = set()\n'
                '    current: list[HeldClaim] = []\n'
                '    for claim in claims:\n'
                '        record = claim.record\n'
                '        if "remote_host" not in record or "replaced_reservation" not in record:\n'
            ),
            (
                '    retired: set[Path] = set()\n'
                '    retained: set[Path] = set()\n'
                '    current: list[HeldClaim] = []\n'
                '    for claim in claims:\n'
                '        record = claim.record\n'
                '        if paths.platform != "macos":\n'
                '            return claims, set()\n'
                '        if "remote_host" not in record or "replaced_reservation" not in record:\n'
            ),
        ),
    ),
    MoveSpec(
        'Interrupted Mac claim replacement sweep', 2,
        'scripts.build_queue.test_mac_run.MacRunTests.test_replacement_sweep_skips_remote_claim_without_replacement',
        'scripts/mac_test/claim_state.py',
        Replacement(
            (
                '        if "remote_host" not in record or "replaced_reservation" not in record:\n'
                '            current.append(claim)\n'
                '            continue\n'
                '        pending = claim_pending_start(paths, claim.path, record).exists()\n'
            ),
            (
                '        pending = claim_pending_start(paths, claim.path, record).exists()\n'
                '        if "remote_host" not in record or "replaced_reservation" not in record:\n'
                '            current.append(claim)\n'
                '            continue\n'
            ),
        ),
    ),
    MoveSpec(
        'Interrupted Mac claim replacement sweep', 3,
        'scripts.build_queue.test_mac_run.MacRunTests.test_pending_start_precedes_legacy_owner_read_in_sweep',
        'scripts/mac_test/claim_state.py',
        CannotMove('The legacy owner and fence checks determine whether the current claim stays.'),
    ),
    MoveSpec(
        'Interrupted Mac claim replacement sweep', 4,
        'scripts.build_queue.test_mac_run.MacRunTests.test_legacy_replacement_with_live_owner_preserves_both_files',
        'scripts/mac_test/claim_state.py',
        Replacement(
            (
                '        if legacy and not pending and not claim_owner_ended(record):\n'
                '            current.append(claim)\n'
                '            continue\n'
                '        try:\n'
                '            retired.update(retire_replaced_reservation(paths, claim.path, record, allow_retry=not legacy and not pending))\n'
                '            if legacy or pending:\n'
            ),
            (
                '        try:\n'
                '            retired.update(retire_replaced_reservation(paths, claim.path, record, allow_retry=not legacy and not pending))\n'
                '            if legacy and not pending and not claim_owner_ended(record):\n'
                '                current.append(claim)\n'
                '                continue\n'
                '            if legacy or pending:\n'
            ),
        ),
    ),
    MoveSpec(
        'Interrupted Mac claim replacement sweep', 6,
        'scripts.build_queue.test_mac_run.MacRunTests.test_replacement_sweep_writes_cleanup_state_only_for_pending_start',
        'scripts/mac_test/claim_state.py',
        Replacement(
            (
                '    for claim in claims:\n'
                '        record = claim.record\n'
                '        if "remote_host" not in record or "replaced_reservation" not in record:\n'
                '            current.append(claim)\n'
                '            continue\n'
                '        pending = claim_pending_start(paths, claim.path, record).exists()\n'
                '        legacy = claim_uses_legacy_fence(record)\n'
                '        if legacy and not pending and not claim_owner_ended(record):\n'
                '            current.append(claim)\n'
                '            continue\n'
                '        try:\n'
                '            retired.update(retire_replaced_reservation(paths, claim.path, record, allow_retry=not legacy and not pending))\n'
                '            if legacy or pending:\n'
                '                # Keep the claim for remote cleanup. Remote work can still run.\n'
                '                completed = record.copy()\n'
                '                del completed["replaced_reservation"]\n'
                '                write_text_atomic(claim.path, json.dumps(completed) + "\\n")\n'
                '                current.append(HeldClaim(claim.scope, claim.path, completed))\n'
                '                continue\n'
                '            claim.path.unlink(missing_ok=True)\n'
                '            retired.add(claim.path)\n'
                '        except ReservationRetirementError as error:\n'
                '            print(str(error), file=sys.stderr)\n'
                '            retained.add(error.path)\n'
                '            current.append(claim)\n'
                '        except OSError as error:\n'
                '            print(str(ReservationRetirementError(claim.path, error)), file=sys.stderr)\n'
                '            current.append(claim)\n'
                '    _sweep_retired_mac_reservations(paths)\n'
            ),
            (
                '    _sweep_retired_mac_reservations(paths)\n'
                '    for claim in claims:\n'
                '        record = claim.record\n'
                '        if "remote_host" not in record or "replaced_reservation" not in record:\n'
                '            current.append(claim)\n'
                '            continue\n'
                '        pending = claim_pending_start(paths, claim.path, record).exists()\n'
                '        legacy = claim_uses_legacy_fence(record)\n'
                '        if legacy and not pending and not claim_owner_ended(record):\n'
                '            current.append(claim)\n'
                '            continue\n'
                '        try:\n'
                '            retired.update(retire_replaced_reservation(paths, claim.path, record, allow_retry=not legacy and not pending))\n'
                '            if legacy or pending:\n'
                '                # Keep the claim for remote cleanup. Remote work can still run.\n'
                '                completed = record.copy()\n'
                '                del completed["replaced_reservation"]\n'
                '                write_text_atomic(claim.path, json.dumps(completed) + "\\n")\n'
                '                current.append(HeldClaim(claim.scope, claim.path, completed))\n'
                '                continue\n'
                '            claim.path.unlink(missing_ok=True)\n'
                '            retired.add(claim.path)\n'
                '        except ReservationRetirementError as error:\n'
                '            print(str(error), file=sys.stderr)\n'
                '            retained.add(error.path)\n'
                '            current.append(claim)\n'
                '        except OSError as error:\n'
                '            print(str(ReservationRetirementError(claim.path, error)), file=sys.stderr)\n'
                '            current.append(claim)\n'
            ),
        ),
    ),
    MoveSpec(
        'Atomic publication helper', 4,
        'scripts.lib.test_step_one_rows.StepOneRows.test_default_publication_mode_uses_an_unlinked_probe',
        'scripts/lib/atomic_file.py',
        CannotMove('The publication uses the mode from the permission probe before it can replace the destination.'),
    ),
    MoveSpec(
        'GPU assigned trial handoff', 1,
        'scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_assigned_gpu_trial_rejects_link_before_root_lock',
        'scripts/aws_target/gpu_size_trial.py',
        Replacement(
            (
                '    folder = host_trial_folder(folder)\n'
                '    root = trial_root()\n'
                '    with ExitStack() as held:\n'
                '        with control_lock(root):\n'
            ),
            (
                '    root = trial_root()\n'
                '    with ExitStack() as held:\n'
                '        with control_lock(root):\n'
                '            folder = host_trial_folder(folder)\n'
            ),
        ),
    ),
    MoveSpec(
        'GPU assigned trial handoff', 2,
        'scripts.aws_target.test_step_one_rows.GpuHandoffRows.test_assigned_trial_locks_root_and_refuses_an_existing_folder',
        'scripts/aws_target/gpu_size_trial.py',
        Replacement(
            (
                '        with control_lock(root):\n'
                '            if folder.exists() or folder.is_symlink():\n'
                "                raise FileExistsError('The new trial folder already exists: ' + str(folder))\n"
                '            # The existing option now reports previous trials for manual removal.\n'
                '            if prune_previous:\n'
                '                previous_folders = [path for path in sorted(root.iterdir())\n'
                "                                    if path.name != '.locks' and (path.is_dir() or path.is_symlink())]\n"
                '                busy = False\n'
                '                for previous in previous_folders:\n'
                "                    print(f'kept for a manual removal list: {previous} (gpu_size_trial, earlier trial)', file=sys.stderr)\n"
                '                    if previous.is_symlink():\n'
                '                        continue\n'
                '                    _ = host_trial_folder(previous)\n'
                '                    try:\n'
                '                        with trial_lock(previous, exclusive=True):\n'
                '                            pass\n'
                '                    except BlockingIOError:\n'
                '                        busy = True\n'
                '                if busy:\n'
                "                    raise ValueError('A GPU trial folder is held by a live run; finish that run before preparing another trial')\n"
                '            _ = held.enter_context(trial_lock(folder))\n'
            ),
            (
                '        _ = held.enter_context(trial_lock(folder))\n'
                '        with control_lock(root):\n'
                '            if folder.exists() or folder.is_symlink():\n'
                "                raise FileExistsError('The new trial folder already exists: ' + str(folder))\n"
                '            # The existing option now reports previous trials for manual removal.\n'
                '            if prune_previous:\n'
                '                previous_folders = [path for path in sorted(root.iterdir())\n'
                "                                    if path.name != '.locks' and (path.is_dir() or path.is_symlink())]\n"
                '                busy = False\n'
                '                for previous in previous_folders:\n'
                "                    print(f'kept for a manual removal list: {previous} (gpu_size_trial, earlier trial)', file=sys.stderr)\n"
                '                    if previous.is_symlink():\n'
                '                        continue\n'
                '                    _ = host_trial_folder(previous)\n'
                '                    try:\n'
                '                        with trial_lock(previous, exclusive=True):\n'
                '                            pass\n'
                '                    except BlockingIOError:\n'
                '                        busy = True\n'
                '                if busy:\n'
                "                    raise ValueError('A GPU trial folder is held by a live run; finish that run before preparing another trial')\n"
            ),
        ),
    ),
    MoveSpec(
        'GPU assigned trial handoff', 3,
        'scripts.aws_target.test_step_one_rows.GpuHandoffRows.test_assigned_trial_keeps_its_lease_after_root_unlock',
        'scripts/aws_target/gpu_size_trial.py',
        Replacement(
            (
                '            _ = held.enter_context(trial_lock(folder))\n'
                '            folder.mkdir(parents=True, exist_ok=False)\n'
            ),
            (
                '            folder.mkdir(parents=True, exist_ok=False)\n'
                '            _ = held.enter_context(trial_lock(folder))\n'
            ),
        ),
    ),
    MoveSpec(
        'GPU assigned trial handoff', 4,
        'scripts.aws_target.test_step_one_rows.GpuHandoffRows.test_assigned_trial_prepares_before_requesting_local_admission',
        'scripts/aws_target/gpu_size_trial.py',
        Replacement(
            (
                "    log = folder / 'prepare.log'\n"
                '    try:\n'
                '        log.touch()\n'
                '        limits = hana_nextest_limits(mode) if isinstance(mode, HanaGpuNextestRequest) else settings()\n'
                "        resolved = checked(['git', 'rev-parse', '--verify', commit + '^{commit}'], repo)\n"
                "        if not re.fullmatch('[0-9a-f]{40}', resolved):\n"
                "            raise ValueError('The trial needs a resolved Git commit')\n"
                '        source = export_source(repo, resolved, folder)\n'
                '        nextest = isinstance(mode, HanaGpuNextestRequest)\n'
                '        environment = trial_environment()\n'
                '        tools = preflight(source, environment, guest_only=True) if nextest else preflight(source, environment)\n'
                "        request: dict[str, object] = {'repo': str(repo), 'commit': resolved, 'tools': tools,\n"
                "            'limits': {'limit_usd': str(limits.limit_usd), 'lifetime_minutes': limits.lifetime_minutes,\n"
                "                       'box_extra_usd': str(limits.box_extra_usd),\n"
                "                       'spot_max_usd_per_hour': {key: str(value) for key, value in limits.spot_max_usd_per_hour.items()}}}\n"
                '        if isinstance(mode, HanaGpuNextestRequest):\n'
                "            request['hana_nextest'] = asdict(mode)\n"
                "        write_json(folder / 'request.json', request)\n"
                '        hold = gate.BuildHoldWait()\n'
                '        hold.wait_until_free()\n'
                '        with gate.gate_reservation(repo, folder, hold, mode=gate.SuiteMode.TARGETED) as place:\n'
                '            hold.wait_until_free()\n'
                "            command = [sys.executable, '-m', 'scripts.aws_target.gpu_size_trial', '--prepare-worker', str(folder)]\n"
                "            with log.open('wb') as output:\n"
                '                process = place.popen(command, cwd=ROOT, env=os.environ, stdout=output, stderr=subprocess.STDOUT)\n'
                '                status = process.wait()\n'
                '            if status:\n'
                "                raise GateRefused(f'GPU trial preparation failed with exit {status}: {log}')\n"
            ),
            (
                "    log = folder / 'prepare.log'\n"
                '    try:\n'
                '        hold = gate.BuildHoldWait()\n'
                '        hold.wait_until_free()\n'
                '        with gate.gate_reservation(repo, folder, hold, mode=gate.SuiteMode.TARGETED) as place:\n'
                '            log.touch()\n'
                '            limits = hana_nextest_limits(mode) if isinstance(mode, HanaGpuNextestRequest) else settings()\n'
                "            resolved = checked(['git', 'rev-parse', '--verify', commit + '^{commit}'], repo)\n"
                "            if not re.fullmatch('[0-9a-f]{40}', resolved):\n"
                "                raise ValueError('The trial needs a resolved Git commit')\n"
                '            source = export_source(repo, resolved, folder)\n'
                '            nextest = isinstance(mode, HanaGpuNextestRequest)\n'
                '            environment = trial_environment()\n'
                '            tools = preflight(source, environment, guest_only=True) if nextest else preflight(source, environment)\n'
                "            request: dict[str, object] = {'repo': str(repo), 'commit': resolved, 'tools': tools,\n"
                "                'limits': {'limit_usd': str(limits.limit_usd), 'lifetime_minutes': limits.lifetime_minutes,\n"
                "                           'box_extra_usd': str(limits.box_extra_usd),\n"
                "                           'spot_max_usd_per_hour': {key: str(value) for key, value in limits.spot_max_usd_per_hour.items()}}}\n"
                '            if isinstance(mode, HanaGpuNextestRequest):\n'
                "                request['hana_nextest'] = asdict(mode)\n"
                "            write_json(folder / 'request.json', request)\n"
                '            hold.wait_until_free()\n'
                "            command = [sys.executable, '-m', 'scripts.aws_target.gpu_size_trial', '--prepare-worker', str(folder)]\n"
                "            with log.open('wb') as output:\n"
                '                process = place.popen(command, cwd=ROOT, env=os.environ, stdout=output, stderr=subprocess.STDOUT)\n'
                '                status = process.wait()\n'
                '            if status:\n'
                "                raise GateRefused(f'GPU trial preparation failed with exit {status}: {log}')\n"
            ),
        ),
    ),
    MoveSpec(
        'GPU assigned trial handoff', 5,
        'scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_gpu_preparation_worker_runs_under_targeted_gate_reservation',
        'scripts/aws_target/gpu_size_trial.py',
        Replacement(
            (
                '        hold.wait_until_free()\n'
                '        with gate.gate_reservation(repo, folder, hold, mode=gate.SuiteMode.TARGETED) as place:\n'
            ),
            (
                '        with gate.gate_reservation(repo, folder, hold, mode=gate.SuiteMode.TARGETED) as place:\n'
                '            hold.wait_until_free()\n'
            ),
        ),
    ),
    MoveSpec(
        'GPU assigned trial handoff', 6,
        'scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_assigned_service_reads_account_paths_while_trial_lease_is_held',
        'scripts/aws_target/gpu_size_trial.py',
        Replacement(
            (
                '    with held_trial(folder):\n'
                '        manifest = validate_prepared(folder).fields\n'
            ),
            (
                '    manifest = validate_prepared(folder).fields\n'
                '    with held_trial(folder):\n'
            ),
        ),
    ),
    MoveSpec(
        'GPU assigned trial handoff', 7,
        'scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_assigned_service_validates_trial_identity_before_launch',
        'scripts/aws_target/gpu_size_trial.py',
        CannotMove('The service executor requires the command built with the verified trial identity.'),
    ),
    MoveSpec(
        'GPU assigned trial handoff', 8,
        'scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_assigned_service_callback_runs_before_the_worker_command',
        'scripts/aws_target/gpu_size_trial.py',
        CannotMove('The post-service cleanup check uses the state recorded by the service started in this row.'),
    ),
    MoveSpec(
        'GPU assigned trial handoff', 10,
        'scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_unstarted_service_validates_manifest_before_input_cleanup',
        'scripts/aws_target/gpu_size_trial.py',
        Replacement(
            (
                "        directory = ssh_target_state_directory('aws')\n"
                "        settings = conf.path('aws_target')\n"
                '        if isinstance(launch, AssignedHanaGpuLaunch):\n'
                '            status = start_service(folder, directory, settings, service, assigned=True)\n'
                '            if not assigned_gpu_cleanup_confirmed(launch.trial):\n'
                '                if assigned_gpu_cleanup_pending(launch.trial):\n'
                "                    raise ValueError('The Hana GPU service has no cleanup confirmation')\n"
                '                remove_unstarted_inputs()\n'
                "                raise ValueError(f'The Hana GPU service did not start (status {status})')\n"
                '        else:\n'
                '            status = start_service(folder, directory, settings, service)\n'
                "        receipt = folder / 'online-result.json'\n"
            ),
            (
                "        receipt = folder / 'online-result.json'\n"
                "        directory = ssh_target_state_directory('aws')\n"
                "        settings = conf.path('aws_target')\n"
                '        if isinstance(launch, AssignedHanaGpuLaunch):\n'
                '            status = start_service(folder, directory, settings, service, assigned=True)\n'
                '            if not assigned_gpu_cleanup_confirmed(launch.trial):\n'
                '                if assigned_gpu_cleanup_pending(launch.trial):\n'
                "                    raise ValueError('The Hana GPU service has no cleanup confirmation')\n"
                '                remove_unstarted_inputs()\n'
                "                raise ValueError(f'The Hana GPU service did not start (status {status})')\n"
                '        else:\n'
                '            status = start_service(folder, directory, settings, service)\n'
            ),
        ),
    ),
    MoveSpec(
        'GPU assigned trial handoff', 11,
        'scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_assigned_trial_reads_exact_result_receipt_manifest_and_attempt',
        'scripts/aws_target/gpu_size_trial.py',
        Replacement(
            (
                "        receipt = folder / 'online-result.json'\n"
                '        if receipt.is_file():\n'
                '            outcome = read_json(receipt)\n'
                "            if outcome.get('status') != 'complete':\n"
                "                raise ValueError(str(outcome.get('reason', 'The Hana GPU worker did not complete')))\n"
                "            size = ledger.text(outcome, 'instance_type')\n"
                '            if size not in request.instance_types:\n'
                "                raise ValueError('The Hana GPU result has the wrong instance type')\n"
                "            attempt = ledger.text(outcome, 'attempt')\n"
                "            manifest = read_json(folder / 'manifest.json')\n"
                "            box = gpu_box(folder, ledger.text(manifest, 'trial'), size, attempt)\n"
                "            return nextest_result(read_json(box / 'finished.json'), attempt, manifest)\n"
                "        error = folder / 'run-error.json'\n"
            ),
            (
                "        error = folder / 'run-error.json'\n"
                "        receipt = folder / 'online-result.json'\n"
                '        if receipt.is_file():\n'
                '            outcome = read_json(receipt)\n'
                "            if outcome.get('status') != 'complete':\n"
                "                raise ValueError(str(outcome.get('reason', 'The Hana GPU worker did not complete')))\n"
                "            size = ledger.text(outcome, 'instance_type')\n"
                '            if size not in request.instance_types:\n'
                "                raise ValueError('The Hana GPU result has the wrong instance type')\n"
                "            attempt = ledger.text(outcome, 'attempt')\n"
                "            manifest = read_json(folder / 'manifest.json')\n"
                "            box = gpu_box(folder, ledger.text(manifest, 'trial'), size, attempt)\n"
                "            return nextest_result(read_json(box / 'finished.json'), attempt, manifest)\n"
            ),
        ),
    ),
    MoveSpec(
        'GPU assigned trial handoff', 12,
        'scripts.aws_target.test_step_one_rows.GpuHandoffRows.test_assigned_trial_reports_saved_error_or_missing_result',
        'scripts/aws_target/gpu_size_trial.py',
        CannotMove('This path reports the saved or missing result and raises.'),
    ),
    MoveSpec(
        'Mirror lease helpers', 1,
        'scripts.copies.test_slot_order.MirrorLeaseOrderTests.test_remote_lease_creates_host_path_before_flock',
        'scripts/copies/copies.py',
        CannotMove('The host lease opens the lock file at the path created in this row.'),
    ),
    MoveSpec(
        'Mirror lease helpers', 2,
        'scripts.copies.test_step_one_rows.StepOneRows.test_remote_host_contention_precedes_the_mirror_lock',
        'scripts/copies/copies.py',
        Replacement(
            (
                '    with _remote_mirror_lock(mirror.host, remote_lease_path(mirror)) as state:\n'
                '        if state is file_lock.LockResult.BUSY:\n'
                '            record = remote_record_path(mirror)\n'
                '            session = read_remote_mirror(record).session if record.exists() else mirror.session\n'
                '            raise BusyRemoteMirror(f"{mirror.host}:{mirror.path}: busy; held by session {session}")\n'
            ),
            (
                '    record = remote_record_path(mirror)\n'
                '    saved_session = read_remote_mirror(record).session if record.exists() else mirror.session\n'
                '    with _remote_mirror_lock(mirror.host, remote_lease_path(mirror)) as state:\n'
                '        if state is file_lock.LockResult.BUSY:\n'
                '            raise BusyRemoteMirror(f"{mirror.host}:{mirror.path}: busy; held by session {saved_session}")\n'
            ),
        ),
    ),
    MoveSpec(
        'Mirror lease helpers', 3,
        'scripts.copies.test_slot_order.MirrorLeaseOrderTests.test_busy_remote_lease_reads_the_saved_session',
        'scripts/copies/copies.py',
        CannotMove('The busy branch raises here. Local mirror lease setup runs on a separate path.'),
    ),
    MoveSpec(
        'Mirror lease helpers', 4,
        'scripts.copies.test_step_one_rows.StepOneRows.test_local_lease_checks_the_parent_lock_inode',
        'scripts/copies/copies.py',
        CannotMove('The per-mirror lock is nested inside the mirror parent lock and its inode check.'),
    ),
    MoveSpec(
        'Mirror lease helpers', 5,
        'scripts.copies.test_step_one_rows.StepOneRows.test_local_lease_creates_parent_and_holds_mirror_lock',
        'scripts/copies/copies.py',
        Replacement(
            (
                '            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n'
                '            check = "mirror process check"\n'
                '            busy = mirror_has_process(tree, scan_mirror_processes((tree,)))\n'
            ),
            (
                '            check = "mirror process check"\n'
                '            busy = mirror_has_process(tree, scan_mirror_processes((tree,)))\n'
                '            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n'
            ),
        ),
    ),
    MoveSpec(
        'Mirror lease helpers', 6,
        'scripts.copies.test_slot_order.MirrorLeaseOrderTests.test_process_scan_runs_while_both_mirror_leases_are_held',
        'scripts/copies/copies.py',
        CannotMove('The busy exit uses the process scan result.'),
    ),
    MoveSpec(
        'Mirror lease helpers', 7,
        'scripts.copies.test_slot_order.MirrorLeaseOrderTests.test_unreadable_process_scan_reports_holder_before_setup',
        'scripts/copies/copies.py',
        Replacement(
            (
                '        if busy:\n'
                '            try:\n'
                '                held = (tree / floor_claims.MIRROR_SESSION).read_text().strip() or "unreadable"\n'
                '            except OSError:\n'
                '                held = "unreadable"\n'
                '            raise CopyError(f"{tree}: busy; held by session {held} ({check})")\n'
                '        if create and create_tree:\n'
                '            tree.mkdir(parents=True, exist_ok=True)\n'
                '            write_text_atomic(tree / floor_claims.MIRROR_SESSION, session + "\\n")\n'
            ),
            (
                '        if create and create_tree:\n'
                '            tree.mkdir(parents=True, exist_ok=True)\n'
                '            write_text_atomic(tree / floor_claims.MIRROR_SESSION, session + "\\n")\n'
                '        if busy:\n'
                '            try:\n'
                '                held = (tree / floor_claims.MIRROR_SESSION).read_text().strip() or "unreadable"\n'
                '            except OSError:\n'
                '                held = "unreadable"\n'
                '            raise CopyError(f"{tree}: busy; held by session {held} ({check})")\n'
            ),
        ),
    ),
    MoveSpec(
        'Mirror lease helpers', 8,
        'scripts.copies.test_slot_order.MirrorLeaseOrderTests.test_probe_setup_sees_mirror_and_session_before_publishing_metadata',
        'scripts/copies/copies.py',
        Replacement(
            (
                '        if create and create_tree:\n'
                '            tree.mkdir(parents=True, exist_ok=True)\n'
                '            write_text_atomic(tree / floor_claims.MIRROR_SESSION, session + "\\n")\n'
                '        token = COMMAND_LOCKS.set((*COMMAND_LOCKS.get(), *claims, *(lease.fileno() for lease in lease_files)))\n'
            ),
            (
                '        token = COMMAND_LOCKS.set((*COMMAND_LOCKS.get(), *claims, *(lease.fileno() for lease in lease_files)))\n'
                '        if create and create_tree:\n'
                '            tree.mkdir(parents=True, exist_ok=True)\n'
                '            write_text_atomic(tree / floor_claims.MIRROR_SESSION, session + "\\n")\n'
            ),
        ),
    ),
    MoveSpec(
        'Mirror lease helpers', 9,
        'scripts.copies.test_slot_order.MirrorLeaseOrderTests.test_mirror_lease_clears_context_and_closes_descriptors_on_exit',
        'scripts/copies/copies.py',
        CannotMove('The command body inherits these file descriptors at yield.'),
    ),
)
