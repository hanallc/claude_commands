"""Source swaps for the step one rows with a named main test."""

from scripts.lib.step_one_moves import CannotMove, MoveSpec, Replacement


ROWS: tuple[MoveSpec, ...] = (
    MoveSpec(
        "free_now", 1,
        "scripts.build_queue.test_mac_run.MacRunTests.test_quoted_origin_uses_the_shared_repository_scope",
        "scripts/mac_test/mac_test.py",
        Replacement(
            "    guest = paths.platform == \"macos\" and mac_kind is MacClaimKind.GUEST\n" +
            "    target_settings = configuration\n" +
            "    if paths.target == eligibility.MAC_LINUX_TARGET:\n" +
            "        if not eligibility.mac_linux_enabled(conf.read(\"build_targets\")):\n",
            "    linux_guest = paths.target == eligibility.MAC_LINUX_TARGET\n" +
            "    guest_enabled = not linux_guest or eligibility.mac_linux_enabled(conf.read(\"build_targets\"))\n" +
            "    guest = paths.platform == \"macos\" and mac_kind is MacClaimKind.GUEST\n" +
            "    target_settings = configuration\n" +
            "    if linux_guest:\n" +
            "        if not guest_enabled:\n",
        ),
    ),
    MoveSpec(
        "free_now", 2,
        "scripts.build_targets.test_mac_linux.MacLinuxRouteTests.test_free_now_recovers_the_guest_enable_key_from_the_repository",
        "scripts/mac_test/mac_test.py",
        CannotMove("The off exit needs the registration result."),
    ),
    MoveSpec(
        "free_now", 4,
        "scripts.mac_test.test_target_state.TargetStateTests.test_explicit_mac_free_now_reads_the_registry_offload_setting",
        "scripts/mac_test/mac_test.py",
        CannotMove("The off exit needs the selected settings."),
    ),
    MoveSpec(
        "free_now", 5,
        "scripts.mac_test.test_mac_test.MacTestCommandTests.test_free_now_answers_from_local_state_alone",
        "scripts/mac_test/mac_test.py",
        Replacement(
            "        if not target_settings.value(\"offload\", conf.on_off):\n" +
            "            return \"off\"\n" +
            "        if not recover_mac_backoff and isinstance(eligibility.read_backoff(time.time(), paths.target),\n" +
            "                                                   eligibility.ActiveBackoff):\n" +
            "            return \"backoff\"\n",
            "        backoff = None\n" +
            "        backoff_error: Exception | None = None\n" +
            "        if not recover_mac_backoff:\n" +
            "            try:\n" +
            "                backoff = eligibility.read_backoff(time.time(), paths.target)\n" +
            "            except (OSError, ValueError) as error:\n" +
            "                backoff_error = error\n" +
            "        if not target_settings.value(\"offload\", conf.on_off):\n" +
            "            return \"off\"\n" +
            "        if backoff_error is not None:\n" +
            "            raise backoff_error\n" +
            "        if isinstance(backoff, eligibility.ActiveBackoff):\n" +
            "            return \"backoff\"\n",
        ),
    ),
    MoveSpec(
        "free_now", 7,
        "scripts.mac_test.test_mac_test.MacTestCommandTests.test_free_now_answers_from_local_state_alone",
        "scripts/mac_test/mac_test.py",
        Replacement(
            "    if paths.target == eligibility.MAC_LINUX_TARGET:\n" +
            "        if not eligibility.mac_linux_enabled(conf.read(\"build_targets\")):\n" +
            "            return \"off\"\n" +
            "        if not recover_mac_backoff and isinstance(eligibility.read_backoff(time.time(), paths.target),\n" +
            "                                                   eligibility.ActiveBackoff):\n" +
            "            return \"backoff\"\n" +
            "    elif not guest:\n" +
            "        if isinstance(target_settings, conf.UseConfiguredValue):\n" +
            "            path = eligibility.config_path() if isinstance(settings, eligibility.DefaultMacSettings) else settings\n" +
            "            target_settings = conf.read(path)\n" +
            "        if not target_settings.value(\"offload\", conf.on_off):\n" +
            "            return \"off\"\n" +
            "        if not recover_mac_backoff and isinstance(eligibility.read_backoff(time.time(), paths.target),\n" +
            "                                                   eligibility.ActiveBackoff):\n" +
            "            return \"backoff\"\n" +
            "    session = claim_state.submitting_session(session)\n",
            "    timer_active = False\n" +
            "    if paths.target == eligibility.MAC_LINUX_TARGET:\n" +
            "        if not eligibility.mac_linux_enabled(conf.read(\"build_targets\")):\n" +
            "            return \"off\"\n" +
            "        timer_active = not recover_mac_backoff and isinstance(eligibility.read_backoff(time.time(), paths.target),\n" +
            "                                                               eligibility.ActiveBackoff)\n" +
            "    elif not guest:\n" +
            "        if isinstance(target_settings, conf.UseConfiguredValue):\n" +
            "            path = eligibility.config_path() if isinstance(settings, eligibility.DefaultMacSettings) else settings\n" +
            "            target_settings = conf.read(path)\n" +
            "        if not target_settings.value(\"offload\", conf.on_off):\n" +
            "            return \"off\"\n" +
            "        timer_active = not recover_mac_backoff and isinstance(eligibility.read_backoff(time.time(), paths.target),\n" +
            "                                                               eligibility.ActiveBackoff)\n" +
            "    try:\n" +
            "        session = claim_state.submitting_session(session)\n" +
            "    except (OSError, ValueError):\n" +
            "        if timer_active:\n" +
            "            return \"backoff\"\n" +
            "        raise\n" +
            "    if timer_active:\n" +
            "        return \"backoff\"\n",
        ),
    ),
    MoveSpec(
        "free_now", 8,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_explicit_session_keeps_the_block_exemption_out_of_the_environment",
        "scripts/mac_test/mac_test.py",
        Replacement(
            "    session = claim_state.submitting_session(session)\n" +
            "    if paths.platform == \"linux\":\n" +
            "        scope = target_claim_scope(paths, str(repo_root))\n" +
            "    else:\n" +
            "        if isinstance(mac_scope, claim_state.ResolveMacRepository):\n" +
            "            if isinstance(mac_repository, claim_state.ResolveMacRepository):\n" +
            "                mac_repository = claim_state.mac_repository_identity(str(repo_root))\n" +
            "            mac_scope = (RepositoryScope(mac_repository.mirror_name, mac_repository.key)\n" +
            "                         if isinstance(mac_repository, claim_state.MacMirrorIdentity) else WHOLE_MAC)\n" +
            "        scope = mac_scope\n",
            "    if paths.platform == \"linux\":\n" +
            "        scope = target_claim_scope(paths, str(repo_root))\n" +
            "    else:\n" +
            "        if isinstance(mac_scope, claim_state.ResolveMacRepository):\n" +
            "            if isinstance(mac_repository, claim_state.ResolveMacRepository):\n" +
            "                mac_repository = claim_state.mac_repository_identity(str(repo_root))\n" +
            "            mac_scope = (RepositoryScope(mac_repository.mirror_name, mac_repository.key)\n" +
            "                         if isinstance(mac_repository, claim_state.MacMirrorIdentity) else WHOLE_MAC)\n" +
            "        scope = mac_scope\n" +
            "    session = claim_state.submitting_session(session)\n",
        ),
    ),
    MoveSpec(
        "free_now", 9,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_failed_reach_stays_bad_for_every_repository_until_a_good_probe",
        "scripts/mac_test/mac_test.py",
        CannotMove("The Linux source lookup needs the common Git directory."),
    ),
    MoveSpec(
        "free_now", 10,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_failed_reach_stays_bad_for_every_repository_until_a_good_probe",
        "scripts/mac_test/claim_state.py",
        CannotMove("The repository key lookup needs the configured source from this read."),
    ),
    MoveSpec(
        "free_now", 11,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_failed_reach_stays_bad_for_every_repository_until_a_good_probe",
        "scripts/mac_test/mac_test.py",
        Replacement(
            "    if paths.platform == \"linux\":\n" +
            "        scope = target_claim_scope(paths, str(repo_root))\n" +
            "    else:\n" +
            "        if isinstance(mac_scope, claim_state.ResolveMacRepository):\n" +
            "            if isinstance(mac_repository, claim_state.ResolveMacRepository):\n" +
            "                mac_repository = claim_state.mac_repository_identity(str(repo_root))\n" +
            "            mac_scope = (RepositoryScope(mac_repository.mirror_name, mac_repository.key)\n" +
            "                         if isinstance(mac_repository, claim_state.MacMirrorIdentity) else WHOLE_MAC)\n" +
            "        scope = mac_scope\n" +
            "    if guest and not isinstance(scope, RepositoryScope):\n" +
            "        return \"state\"\n" +
            "    try:\n" +
            "        block = blocking_claim_block(paths, session)\n" +
            "        if not isinstance(block, NoMacBlock):\n" +
            "            return \"blocked\"\n" +
            "        claims = read_claims(paths)\n" +
            "    except (OSError, StateReadError):\n" +
            "        return \"state\"\n",
            "    if paths.platform != \"linux\":\n" +
            "        if isinstance(mac_scope, claim_state.ResolveMacRepository):\n" +
            "            if isinstance(mac_repository, claim_state.ResolveMacRepository):\n" +
            "                mac_repository = claim_state.mac_repository_identity(str(repo_root))\n" +
            "            mac_scope = (RepositoryScope(mac_repository.mirror_name, mac_repository.key)\n" +
            "                         if isinstance(mac_repository, claim_state.MacMirrorIdentity) else WHOLE_MAC)\n" +
            "        scope = mac_scope\n" +
            "    if guest and not isinstance(scope, RepositoryScope):\n" +
            "        return \"state\"\n" +
            "    try:\n" +
            "        block = blocking_claim_block(paths, session)\n" +
            "    except (OSError, StateReadError):\n" +
            "        return \"state\"\n" +
            "    if paths.platform == \"linux\":\n" +
            "        scope = target_claim_scope(paths, str(repo_root))\n" +
            "    if not isinstance(block, NoMacBlock):\n" +
            "        return \"blocked\"\n" +
            "    try:\n" +
            "        claims = read_claims(paths)\n" +
            "    except (OSError, StateReadError):\n" +
            "        return \"state\"\n",
        ),
    ),
    MoveSpec(
        "free_now", 12,
        "scripts.mac_test.test_mac_test.MacTestCommandTests.test_free_now_answers_for_the_named_repository",
        "scripts/mac_test/mac_test.py",
        CannotMove("The native guest exit needs the resolved scope."),
    ),
    MoveSpec(
        "free_now", 14,
        "scripts.mac_test.test_mac_test.MacTestCommandTests.test_free_now_answers_from_local_state_alone",
        "scripts/mac_test/mac_test.py",
        CannotMove("The block exit needs the decoded block."),
    ),
    MoveSpec(
        "free_now", 16,
        "scripts.mac_test.test_mac_test.MacTestCommandTests.test_free_now_answers_for_the_named_repository",
        "scripts/mac_test/mac_test.py",
        CannotMove("The claim reader needs the list of paths before opening each path."),
    ),
    MoveSpec(
        "free_now", 17,
        "scripts.mac_test.test_mac_test.MacTestCommandTests.test_free_now_answers_for_the_named_repository",
        "scripts/mac_test/mac_test.py",
        Replacement(
            "        claims = read_claims(paths)\n" +
            "    except (OSError, StateReadError):\n" +
            "        return \"state\"\n" +
            "    repository_name = (None if guest else repository.repo_name(str(repo_root)) if paths.platform == \"linux\"\n" +
            "                       else scope.name if isinstance(scope, RepositoryScope) else None)\n",
            "        files = claim_state.claim_files(paths)\n" +
            "    except (OSError, StateReadError):\n" +
            "        return \"state\"\n" +
            "    repository_name = (None if guest else repository.repo_name(str(repo_root)) if paths.platform == \"linux\"\n" +
            "                       else scope.name if isinstance(scope, RepositoryScope) else None)\n" +
            "    try:\n" +
            "        claims = read_claims(paths, files=files)\n" +
            "    except (OSError, StateReadError):\n" +
            "        return \"state\"\n",
        ),
        extra_edits=(
            ("scripts/mac_test/claim_state.py", Replacement(
                "def read_claims(paths: StatePaths) -> tuple[HeldClaim, ...]:\n" +
                "    \"\"\"Read saved claim scopes from oldest to newest.\"\"\"\n" +
                "    held: list[HeldClaim] = []\n" +
                "    for path in claim_files(paths):\n",
                "def read_claims(paths: StatePaths, *, files: tuple[Path, ...] | None = None) -> tuple[HeldClaim, ...]:\n" +
                "    \"\"\"Read saved claim scopes from oldest to newest.\"\"\"\n" +
                "    held: list[HeldClaim] = []\n" +
                "    for path in claim_files(paths) if files is None else files:\n",
            )),
        ),
    ),
    MoveSpec(
        "free_now", 18,
        "scripts.mac_test.test_mac_test.MacTestCommandTests.test_free_now_answers_from_local_state_alone",
        "scripts/mac_test/mac_test.py",
        Replacement(
            "    try:\n" +
            "        block = blocking_claim_block(paths, session)\n" +
            "        if not isinstance(block, NoMacBlock):\n" +
            "            return \"blocked\"\n" +
            "        claims = read_claims(paths)\n" +
            "    except (OSError, StateReadError):\n" +
            "        return \"state\"\n" +
            "    repository_name = (None if guest else repository.repo_name(str(repo_root)) if paths.platform == \"linux\"\n" +
            "                       else scope.name if isinstance(scope, RepositoryScope) else None)\n",
            "    def timer_repository_name() -> str | None:\n" +
            "        return (None if guest else repository.repo_name(str(repo_root)) if paths.platform == \"linux\"\n" +
            "                else scope.name if isinstance(scope, RepositoryScope) else None)\n" +
            "\n" +
            "    try:\n" +
            "        block = blocking_claim_block(paths, session)\n" +
            "        if not isinstance(block, NoMacBlock):\n" +
            "            return \"blocked\"\n" +
            "        claims = read_claims(paths)\n" +
            "    except (OSError, StateReadError):\n" +
            "        try:\n" +
            "            _ = timer_repository_name()\n" +
            "        except (OSError, ValueError):\n" +
            "            pass\n" +
            "        return \"state\"\n" +
            "    repository_name = timer_repository_name()\n",
        ),
    ),
    MoveSpec(
        "free_now", 19,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_version_decline_stays_repository_specific_after_backoff_expires",
        "scripts/mac_test/mac_test.py",
        CannotMove("The busy timer lookup uses the repository name as its file key."),
    ),
    MoveSpec(
        "free_now", 21,
        "scripts.mac_test.test_mac_test.MacTestCommandTests.test_free_now_answers_for_the_named_repository",
        "scripts/mac_test/mac_test.py",
        Replacement(
            "    if repository_name is not None and isinstance(\n" +
            "            eligibility.read_mirror_busy(time.time(), repository_name, paths.target), eligibility.ActiveBackoff):\n" +
            "        return \"busy\"\n" +
            "    if paths.platform == \"macos\" and isinstance(scope, RepositoryScope):\n" +
            "        active = tuple(claim for claim in claims if run_is_live(claim.record)\n" +
            "                       and (guest or not ((cleanup_claim_matches(paths, claim, scope)\n" +
            "                                          and recoverable_kept_claim(claim.record))\n" +
            "                                         or (not copy and claim_scope_matches(paths, claim, scope)\n" +
            "                                             and copy_gives_way(claim.record)))))\n" +
            "        held = bool(mac_claim_holders(scope, active, kind=mac_kind, mirror_name=repository_name or \"\"))\n",
            "    timer_active = repository_name is not None and isinstance(\n" +
            "        eligibility.read_mirror_busy(time.time(), repository_name, paths.target), eligibility.ActiveBackoff)\n" +
            "    if paths.platform == \"macos\" and isinstance(scope, RepositoryScope):\n" +
            "        active: list[HeldClaim] = []\n" +
            "        for claim in claims:\n" +
            "            live = run_is_live(claim.record)\n" +
            "            if timer_active:\n" +
            "                return \"busy\"\n" +
            "            if live and (guest or not (\n" +
            "                    (cleanup_claim_matches(paths, claim, scope) and recoverable_kept_claim(claim.record))\n" +
            "                    or (not copy and claim_scope_matches(paths, claim, scope) and copy_gives_way(claim.record)))):\n" +
            "                active.append(claim)\n" +
            "        if timer_active:\n" +
            "            return \"busy\"\n" +
            "        held = bool(mac_claim_holders(scope, tuple(active), kind=mac_kind, mirror_name=repository_name or \"\"))\n" +
            "    elif timer_active:\n" +
            "        return \"busy\"\n",
        ),
    ),
    MoveSpec(
        "free_now", 22,
        "scripts.mac_test.test_mac_test.MacTestCommandTests.test_copy_claim_record_status_and_free_now",
        "scripts/mac_test/mac_test.py",
        Replacement(
            "        active = tuple(claim for claim in claims if run_is_live(claim.record)\n" +
            "                       and (guest or not ((cleanup_claim_matches(paths, claim, scope)\n" +
            "                                          and recoverable_kept_claim(claim.record))\n" +
            "                                         or (not copy and claim_scope_matches(paths, claim, scope)\n" +
            "                                             and copy_gives_way(claim.record)))))\n" +
            "        held = bool(mac_claim_holders(scope, active, kind=mac_kind, mirror_name=repository_name or \"\"))\n",
            "        active = []\n" +
            "        for claim in claims:\n" +
            "            cleanup = (not guest and cleanup_claim_matches(paths, claim, scope)\n" +
            "                       and recoverable_kept_claim(claim.record))\n" +
            "            if not run_is_live(claim.record) or cleanup:\n" +
            "                continue\n" +
            "            if guest or copy or not claim_scope_matches(paths, claim, scope) or not copy_gives_way(claim.record):\n" +
            "                active.append(claim)\n" +
            "        held = bool(mac_claim_holders(scope, tuple(active), kind=mac_kind, mirror_name=repository_name or \"\"))\n",
        ),
    ),
    MoveSpec(
        "free_now", 23,
        "scripts.mac_test.test_mac_return.MacReturnTests.test_service_observation_after_reboot_keeps_the_claim_and_leaves_the_mac_free",
        "scripts/mac_test/mac_test.py",
        Replacement(
            "                       and (guest or not ((cleanup_claim_matches(paths, claim, scope)\n" +
            "                                          and recoverable_kept_claim(claim.record))\n" +
            "                                         or (not copy and claim_scope_matches(paths, claim, scope)\n" +
            "                                             and copy_gives_way(claim.record)))))\n",
            "                       and (guest or not ((not copy and claim_scope_matches(paths, claim, scope)\n" +
            "                                          and copy_gives_way(claim.record))\n" +
            "                                         or (cleanup_claim_matches(paths, claim, scope)\n" +
            "                                             and recoverable_kept_claim(claim.record)))))\n",
        ),
    ),
    MoveSpec(
        "free_now", 25,
        "scripts.mac_test.test_mac_test.MacTestCommandTests.test_free_now_answers_for_the_named_repository",
        "scripts/mac_test/mac_test.py",
        CannotMove("The Linux overlap check belongs to a different platform branch."),
    ),
    MoveSpec(
        "free_now", 26,
        "scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_occupied_repository_excludes_target_before_ssh",
        "scripts/mac_test/mac_test.py",
        Replacement(
            "        held = any(scopes_overlap(claim.scope, scope) and run_holds_work(claim.record)\n" +
            "                   and (copy or not copy_gives_way(claim.record)) for claim in claims)\n",
            "        held = any(run_holds_work(claim.record) and scopes_overlap(claim.scope, scope)\n" +
            "                   and (copy or not copy_gives_way(claim.record)) for claim in claims)\n",
        ),
    ),
    MoveSpec(
        "free_now", 27,
        "scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_occupied_repository_excludes_target_before_ssh",
        "scripts/mac_test/mac_test.py",
        Replacement(
            "        held = any(scopes_overlap(claim.scope, scope) and run_holds_work(claim.record)\n" +
            "                   and (copy or not copy_gives_way(claim.record)) for claim in claims)\n",
            "        held = any(scopes_overlap(claim.scope, scope) and (copy or not copy_gives_way(claim.record))\n" +
            "                   and run_holds_work(claim.record) for claim in claims)\n",
        ),
    ),
    MoveSpec(
        "free_now", 28,
        "scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_occupied_repository_excludes_target_before_ssh",
        "scripts/mac_test/mac_test.py",
        CannotMove("The whole-Mac claim scan belongs to a different platform branch."),
    ),
    MoveSpec(
        "free_now", 29,
        "scripts.mac_test.test_mac_test.MacTestCommandTests.test_free_now_answers_from_local_state_alone",
        "scripts/mac_test/mac_test.py",
        CannotMove("The busy exit needs the result of this scan."),
    ),
    MoveSpec(
        "free_now", 30,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_bad_mark_preserves_busy_blocked_and_off_precedence",
        "scripts/mac_test/mac_test.py",
        Replacement(
            "    if held:\n" +
            "        return \"busy\"\n" +
            "    if isinstance(eligibility.read_failed_probe(paths.target), eligibility.FailedProbe):\n" +
            "        return \"bad\"\n",
            "    failed_probe = eligibility.read_failed_probe(paths.target)\n" +
            "    if held:\n" +
            "        return \"busy\"\n" +
            "    if isinstance(failed_probe, eligibility.FailedProbe):\n" +
            "        return \"bad\"\n",
        ),
    ),
    MoveSpec(
        "free_now", 32,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_failed_reach_stays_bad_for_every_repository_until_a_good_probe",
        "scripts/mac_test/mac_test.py",
        Replacement(
            "    if isinstance(eligibility.read_failed_probe(paths.target), eligibility.FailedProbe):\n" +
            "        return \"bad\"\n" +
            "    if guest:\n" +
            "        return \"free\"\n",
            "    failed_probe = eligibility.read_failed_probe(paths.target)\n" +
            "    guest_result = \"free\" if guest else None\n" +
            "    if isinstance(failed_probe, eligibility.FailedProbe):\n" +
            "        return \"bad\"\n" +
            "    if guest_result is not None:\n" +
            "        return guest_result\n",
        ),
    ),
    MoveSpec(
        "free_now", 35,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_version_decline_stays_repository_specific_after_backoff_expires",
        "scripts/mac_test/mac_test.py",
        CannotMove("This return ends the function. There is no later machine step."),
    ),
    MoveSpec(
        "command_free_now", 1,
        "scripts.mac_test.test_target_state.TargetStateTests.test_explicit_mac_free_now_reads_the_registry_offload_setting",
        "scripts/mac_test/mac_test.py",
        Replacement(
            "    try:\n" +
            "        paths = state_paths(args.target)\n" +
            "        return dispatch_command(args, paths)\n",
            "    try:\n" +
            "        if args.command == \"free-now\":\n" +
            "            from scripts.mac_test import eligibility\n" +
            "\n" +
            "            settings = Path(args.settings) if args.settings else eligibility.DEFAULT_MAC_SETTINGS\n" +
            "            if not args.settings and args.target:\n" +
            "                settings = config_path(args.target)\n" +
            "            paths = state_paths(args.target)\n" +
            "            answer = free_now(paths, settings, Path(args.repo_root), args.copy, session=args.session)\n" +
            "            print(answer)\n" +
            "            return 0 if answer == \"free\" else 1\n" +
            "        paths = state_paths(args.target)\n" +
            "        return dispatch_command(args, paths)\n",
        ),
    ),
    MoveSpec(
        "command_free_now", 2,
        "scripts.mac_test.test_target_state.TargetStateTests.test_explicit_mac_free_now_reads_the_registry_offload_setting",
        "scripts/mac_test/mac_test.py",
        CannotMove("The free_now call needs the selected settings path."),
    ),
    MoveSpec(
        "command_free_now", 3,
        "scripts.mac_test.test_mac_test.MacTestCommandTests.test_free_now_answers_from_local_state_alone",
        "scripts/mac_test/mac_test.py",
        CannotMove("The print uses the returned answer."),
    ),
    MoveSpec(
        "command_free_now", 4,
        "scripts.mac_test.test_mac_test.MacTestCommandTests.test_free_now_answers_from_local_state_alone",
        "scripts/mac_test/mac_test.py",
        CannotMove("The print and return finish the command. There is no later step."),
    ),
    MoveSpec(
        "Hana read_evidence", 1,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_mend_and_unreadable_journals_refuse_evidence",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "    now = time.time()\n" +
            "    target_name = key.destination.target\n" +
            "    policy = configured_route(workload, request.constraints.repository,\n" +
            "        request.constraints.command_kind if isinstance(request.constraints.command_kind, str) else '')\n",
            "    policy = configured_route(workload, request.constraints.repository,\n" +
            "        request.constraints.command_kind if isinstance(request.constraints.command_kind, str) else '')\n" +
            "    now = time.time()\n" +
            "    target_name = key.destination.target\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 2,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_mend_and_unreadable_journals_refuse_evidence",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The route refusal uses the result of configured_route."),
    ),
    MoveSpec(
        "Hana read_evidence", 6,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_missing_image_digest_excludes_the_box_before_assignment",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The lock setup needs the resolved claim directory."),
    ),
    MoveSpec(
        "Hana read_evidence", 9,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_resource_hold_preserves_the_session_block",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "        blocked = not isinstance(mac_test.blocking_claim_block(paths, key.session), mac_test.NoMacBlock)\n" +
            "        snapshot = controller.inspect()\n",
            "        snapshot = controller.inspect()\n" +
            "        blocked = not isinstance(mac_test.blocking_claim_block(paths, key.session), mac_test.NoMacBlock)\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 10,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_mend_and_unreadable_journals_refuse_evidence",
        "scripts/aws_target/controller_lock.py",
        Replacement(
            "    with control_lock(directory, existing=existing):\n" +
            "        # A resource command needs the controller lock to take the hold.\n" +
            "        with _hana_resource_hold(directory) as result:\n" +
            "            pass\n" +
            "        yield result\n",
            "    with _hana_resource_hold(directory) as result:\n" +
            "        pass\n" +
            "    with control_lock(directory, existing=existing):\n" +
            "        yield result\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 11,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_resource_hold_preserves_the_session_block",
        "scripts/aws_target/hana_box.py",
        Replacement(
            "            with hana_work_lock(self.directory) as access:\n" +
            "                if access is file_lock.LockResult.BUSY or hana_replacement_record.held(self.directory):\n" +
            "                    return HanaResourcesHeld()\n" +
            "                return self.read_saved_lifecycle()\n",
            "            replacement_held = hana_replacement_record.held(self.directory)\n" +
            "            with hana_work_lock(self.directory) as access:\n" +
            "                if access is file_lock.LockResult.BUSY or replacement_held:\n" +
            "                    return HanaResourcesHeld()\n" +
            "                return self.read_saved_lifecycle()\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 13,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_mend_and_unreadable_journals_refuse_evidence",
        "scripts/aws_target/hana_box.py",
        CannotMove("The settlement path uses the resource-hold result. A lifecycle read takes the other branch."),
    ),
    MoveSpec(
        "Hana read_evidence", 14,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_placement_releases_only_a_dead_claim_after_lifecycle_abandonment",
        "scripts/aws_target/hana_box.py",
        Replacement(
            "        try:\n" +
            "            with control_lock(self.directory):\n" +
            "                return self.read_saved_lifecycle()\n",
            "        try:\n" +
            "            lifecycle = self.read_saved_lifecycle()\n" +
            "            with control_lock(self.directory):\n" +
            "                return lifecycle\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 15,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_placement_releases_only_a_dead_claim_after_lifecycle_abandonment",
        "scripts/aws_target/hana_box.py",
        CannotMove("The blocked or busy exit needs the settlement result."),
    ),
    MoveSpec(
        "Hana read_evidence", 16,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_resource_hold_preserves_the_session_block",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "        if isinstance(snapshot, box.HanaResourcesHeld):\n" +
            "            snapshot = controller.inspect_for_settlement()\n" +
            "            if not isinstance(snapshot, box.HanaLifecycleEvidence):\n" +
            "                return placement.FreshHostEvidence(key, now, '',\n" +
            "                    placement.TemporaryExclusion('blocked' if blocked else 'busy'))\n" +
            "            resources_held = True\n" +
            "        if isinstance(snapshot, HanaUnprovisioned):\n" +
            "            return placement.FreshHostEvidence(key, now, '', placement.TemporaryExclusion('unprovisioned'))\n" +
            "        if isinstance(snapshot, HanaLifecycleUnavailable):\n" +
            "            return placement.HostEvidenceUnavailable(key, snapshot.observed_at, snapshot.reason)\n" +
            "        held: list[claim_state.HeldClaim] = []\n" +
            "        for claim in claim_state.read_claims(paths):\n",
            "        if isinstance(snapshot, box.HanaResourcesHeld):\n" +
            "            snapshot = controller.inspect_for_settlement()\n" +
            "            claims = claim_state.read_claims(paths)\n" +
            "            if not isinstance(snapshot, box.HanaLifecycleEvidence):\n" +
            "                return placement.FreshHostEvidence(key, now, '',\n" +
            "                    placement.TemporaryExclusion('blocked' if blocked else 'busy'))\n" +
            "            resources_held = True\n" +
            "        else:\n" +
            "            if isinstance(snapshot, HanaUnprovisioned):\n" +
            "                return placement.FreshHostEvidence(key, now, '', placement.TemporaryExclusion('unprovisioned'))\n" +
            "            if isinstance(snapshot, HanaLifecycleUnavailable):\n" +
            "                return placement.HostEvidenceUnavailable(key, snapshot.observed_at, snapshot.reason)\n" +
            "            claims = claim_state.read_claims(paths)\n" +
            "        held: list[claim_state.HeldClaim] = []\n" +
            "        for claim in claims:\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 17,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_mend_and_unreadable_journals_refuse_evidence",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "        if isinstance(snapshot, HanaUnprovisioned):\n" +
            "            return placement.FreshHostEvidence(key, now, '', placement.TemporaryExclusion('unprovisioned'))\n" +
            "        if isinstance(snapshot, HanaLifecycleUnavailable):\n" +
            "            return placement.HostEvidenceUnavailable(key, snapshot.observed_at, snapshot.reason)\n" +
            "        held: list[claim_state.HeldClaim] = []\n" +
            "        for claim in claim_state.read_claims(paths):\n",
            "        claims = claim_state.read_claims(paths)\n" +
            "        if isinstance(snapshot, HanaUnprovisioned):\n" +
            "            return placement.FreshHostEvidence(key, now, '', placement.TemporaryExclusion('unprovisioned'))\n" +
            "        if isinstance(snapshot, HanaLifecycleUnavailable):\n" +
            "            return placement.HostEvidenceUnavailable(key, snapshot.observed_at, snapshot.reason)\n" +
            "        held: list[claim_state.HeldClaim] = []\n" +
            "        for claim in claims:\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 18,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_placement_releases_only_a_dead_claim_after_lifecycle_abandonment",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The claim identity and lifecycle checks need the decoded claims."),
    ),
    MoveSpec(
        "Hana read_evidence", 19,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_placement_releases_only_a_dead_claim_after_lifecycle_abandonment",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "            if ('remote_host' not in record or record['remote_host'] != transport.host\n" +
            "                    or execution != execution_identity.assigned_claim_id(record['episode'], record['attempt'])\n" +
            "                    or snapshot.state in (box.Lifecycle.STARTING, box.Lifecycle.STOPPING)\n" +
            "                    or isinstance(snapshot.operation, box.PendingOperation) and snapshot.operation.execution == execution):\n" +
            "                held.append(claim)\n" +
            "                continue\n" +
            "            if _holder_ended(record['pid'], record['proc_start']):\n",
            "            owner_ended = _holder_ended(record['pid'], record['proc_start'])\n" +
            "            if ('remote_host' not in record or record['remote_host'] != transport.host\n" +
            "                    or execution != execution_identity.assigned_claim_id(record['episode'], record['attempt'])\n" +
            "                    or snapshot.state in (box.Lifecycle.STARTING, box.Lifecycle.STOPPING)\n" +
            "                    or isinstance(snapshot.operation, box.PendingOperation) and snapshot.operation.execution == execution):\n" +
            "                held.append(claim)\n" +
            "                continue\n" +
            "            if owner_ended:\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 20,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_placement_releases_only_a_dead_claim_after_lifecycle_abandonment",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "            if _holder_ended(record['pid'], record['proc_start']):\n" +
            "                reference = placement.ProviderClaimReference('ssh', target_name, claim.scope,\n" +
            "                    execution, record['episode'], record['attempt'])\n" +
            "                if not dispatch_claim_boot_matches(controller.directory, reference, record.get('instance_generation', '')):\n" +
            "                    held.append(claim)\n" +
            "                    continue\n",
            "            reference = placement.ProviderClaimReference('ssh', target_name, claim.scope,\n" +
            "                execution, record['episode'], record['attempt'])\n" +
            "            boot_matches = dispatch_claim_boot_matches(controller.directory, reference, record.get('instance_generation', ''))\n" +
            "            if _holder_ended(record['pid'], record['proc_start']):\n" +
            "                if not boot_matches:\n" +
            "                    held.append(claim)\n" +
            "                    continue\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 21,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_placement_releases_only_a_dead_claim_after_lifecycle_abandonment",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "                if not dispatch_claim_boot_matches(controller.directory, reference, record.get('instance_generation', '')):\n" +
            "                    held.append(claim)\n" +
            "                    continue\n" +
            "                attached = any(row.execution == execution for row in snapshot.claims)\n" +
            "                release = partial(_release_claims, controller, execution, (claim,), detached_only=not attached)\n" +
            "                if claim_admission_refused(controller.directory, reference):\n",
            "                admission_refused = claim_admission_refused(controller.directory, reference)\n" +
            "                if not dispatch_claim_boot_matches(controller.directory, reference, record.get('instance_generation', '')):\n" +
            "                    held.append(claim)\n" +
            "                    continue\n" +
            "                attached = any(row.execution == execution for row in snapshot.claims)\n" +
            "                release = partial(_release_claims, controller, execution, (claim,), detached_only=not attached)\n" +
            "                if admission_refused:\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 22,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_placement_releases_a_dead_claim_after_command_admission_refusal",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "                if claim_admission_refused(controller.directory, reference):\n" +
            "                    if not attached and isinstance(release(), HanaClaimReleased):\n" +
            "                        continue\n" +
            "                # The lifecycle controller owns a start until a journal proves that dispatch did not occur.\n" +
            "                elif not attached or isinstance(read_claim_execution(controller.directory, reference),\n" +
            "                                                execution_identity.ExecutionNotStarted):\n",
            "                execution_state = read_claim_execution(controller.directory, reference) if attached else None\n" +
            "                if claim_admission_refused(controller.directory, reference):\n" +
            "                    if not attached and isinstance(release(), HanaClaimReleased):\n" +
            "                        continue\n" +
            "                # The lifecycle controller owns a start until a journal proves that dispatch did not occur.\n" +
            "                elif not attached or isinstance(execution_state, execution_identity.ExecutionNotStarted):\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 24,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_placement_releases_only_a_dead_claim_after_lifecycle_abandonment",
        "scripts/aws_target/hana_execution.py",
        Replacement(
            "    try:\n" +
            "        with _journal_lock(directory, execution):\n" +
            "            if execution_path(directory, execution).exists():\n" +
            "                row = _read_journal(directory, execution)\n" +
            "                if (_journal_attempt(row) != (reference.episode, reference.attempt)\n" +
            "                        or row.get('kind') != 'unpublished' and (row['command_settled'] is not True\n" +
            "                            or not isinstance(_terminal(row), execution_identity.HanaCommandAdmissionRefused))):\n" +
            "                    return HanaSettlementPending('The Hana attempt already has a command dispatch')\n" +
            "            else:\n",
            "    try:\n" +
            "        journal = execution_path(directory, execution).exists()\n" +
            "        if journal:\n" +
            "            row = _read_journal(directory, execution)\n" +
            "        with _journal_lock(directory, execution):\n" +
            "            if journal:\n" +
            "                if (_journal_attempt(row) != (reference.episode, reference.attempt)\n" +
            "                        or row.get('kind') != 'unpublished' and (row['command_settled'] is not True\n" +
            "                            or not isinstance(_terminal(row), execution_identity.HanaCommandAdmissionRefused))):\n" +
            "                    return HanaSettlementPending('The Hana attempt already has a command dispatch')\n" +
            "            else:\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 25,
        "scripts.aws_target.test_hana_execution.HanaExecutionTests.test_refusal_cannot_replace_an_existing_executable_dispatch",
        "scripts/aws_target/hana_execution.py",
        CannotMove("The closure write uses the existing journal check to select the unpublished path."),
    ),
    MoveSpec(
        "Hana read_evidence", 26,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_placement_releases_only_a_dead_claim_after_lifecycle_abandonment",
        "scripts/aws_target/hana_execution.py",
        Replacement(
            "                             cancelled: bool = False) -> HanaSettlement:\n" +
            "    \"\"\"Close an unpublished claim or resume release of a confirmed admission refusal.\"\"\"\n" +
            "    execution = reference.claim_id\n" +
            "    try:\n" +
            "        with _journal_lock(directory, execution):\n" +
            "            if execution_path(directory, execution).exists():\n" +
            "                row = _read_journal(directory, execution)\n" +
            "                if (_journal_attempt(row) != (reference.episode, reference.attempt)\n" +
            "                        or row.get('kind') != 'unpublished' and (row['command_settled'] is not True\n" +
            "                            or not isinstance(_terminal(row), execution_identity.HanaCommandAdmissionRefused))):\n" +
            "                    return HanaSettlementPending('The Hana attempt already has a command dispatch')\n" +
            "            else:\n" +
            "                refusal = isinstance(reason, execution_identity.HanaCommandAdmissionRefused) and not cancelled\n" +
            "                kind = 'hana_command_admission_refused' if refusal else 'cancelled' if cancelled else 'prelaunch'\n" +
            "                detail = reason if isinstance(reason, str) else reason.reason\n" +
            "                row: dict[str, object] = {'version': 1, 'kind': 'unpublished', 'claim_id': execution,\n" +
            "                    'episode': reference.episode, 'attempt': reference.attempt, 'phase': 'fenced',\n" +
            "                    'evidence': hana_protocol.encode_evidence(execution_identity.ExecutionNotStarted()), 'publication_attempted': False,\n" +
            "                    'command_settled': True, 'outcome': {'kind': kind, 'reason': detail}}\n" +
            "                _save_journal(directory, execution, row)\n",
            "                             cancelled: bool = False,\n" +
            "                             before_fence: Callable[[], None] = lambda: None) -> HanaSettlement:\n" +
            "    \"\"\"Close an unpublished claim or resume release of a confirmed admission refusal.\"\"\"\n" +
            "    execution = reference.claim_id\n" +
            "    try:\n" +
            "        with _journal_lock(directory, execution):\n" +
            "            if execution_path(directory, execution).exists():\n" +
            "                row = _read_journal(directory, execution)\n" +
            "                if (_journal_attempt(row) != (reference.episode, reference.attempt)\n" +
            "                        or row.get('kind') != 'unpublished' and (row['command_settled'] is not True\n" +
            "                            or not isinstance(_terminal(row), execution_identity.HanaCommandAdmissionRefused))):\n" +
            "                    return HanaSettlementPending('The Hana attempt already has a command dispatch')\n" +
            "            else:\n" +
            "                refusal = isinstance(reason, execution_identity.HanaCommandAdmissionRefused) and not cancelled\n" +
            "                kind = 'hana_command_admission_refused' if refusal else 'cancelled' if cancelled else 'prelaunch'\n" +
            "                detail = reason if isinstance(reason, str) else reason.reason\n" +
            "                row: dict[str, object] = {'version': 1, 'kind': 'unpublished', 'claim_id': execution,\n" +
            "                    'episode': reference.episode, 'attempt': reference.attempt, 'phase': 'fenced',\n" +
            "                    'evidence': hana_protocol.encode_evidence(execution_identity.ExecutionNotStarted()), 'publication_attempted': False,\n" +
            "                    'command_settled': True, 'outcome': {'kind': kind, 'reason': detail}}\n" +
            "                before_fence()\n" +
            "                _save_journal(directory, execution, row)\n",
        ),
        extra_edits=(
            ("scripts/aws_target/hana_placement_adapter.py", Replacement(
                "                    *, detached_only: bool = False) -> HanaClaimRelease:\n" +
                "    from scripts.aws_target import hana_box as box\n" +
                "\n" +
                "    snapshot = controller.inspect_for_settlement()\n",
                "                    *, detached_only: bool = False,\n" +
                "                    snapshot: box.HanaLifecycleEvidence | HanaUnprovisioned | HanaLifecycleUnavailable | None = None\n" +
                "                    ) -> HanaClaimRelease:\n" +
                "    from scripts.aws_target import hana_box as box\n" +
                "\n" +
                "    if snapshot is None:\n" +
                "        snapshot = controller.inspect_for_settlement()\n",
            )),
            ("scripts/aws_target/hana_placement_adapter.py", Replacement(
                "                    closed = settle_unpublished_claim(controller.directory, reference, release_claim=release,\n" +
                "                        reason='The Hana start owner exited')\n",
                "                    from contextlib import ExitStack\n" +
                "                    from scripts.aws_target.controller_lock import control_lock\n" +
                "\n" +
                "                    with ExitStack() as inspection:\n" +
                "                        inspection_started = False\n" +
                "                        lock_error: Exception | None = None\n" +
                "\n" +
                "                        def take_lock_before_fence() -> None:\n" +
                "                            nonlocal inspection_started, lock_error\n" +
                "                            inspection_started = True\n" +
                "                            try:\n" +
                "                                _ = inspection.enter_context(control_lock(controller.directory))\n" +
                "                            except (OSError, ValueError, KeyError, TypeError) as error:\n" +
                "                                lock_error = error\n" +
                "\n" +
                "                        def release_after_inspection() -> HanaClaimRelease:\n" +
                "                            if not inspection_started:\n" +
                "                                return release()\n" +
                "                            try:\n" +
                "                                if lock_error is not None:\n" +
                "                                    raise lock_error\n" +
                "                                try:\n" +
                "                                    settlement = controller.read_saved_lifecycle()\n" +
                "                                finally:\n" +
                "                                    inspection.close()\n" +
                "                            except (OSError, ValueError, KeyError, TypeError) as error:\n" +
                "                                settlement = HanaLifecycleUnavailable(type(error).__name__, int(controller.clock()))\n" +
                "                            return release(snapshot=settlement)\n" +
                "\n" +
                "                        closed = settle_unpublished_claim(controller.directory, reference,\n" +
                "                            release_claim=release_after_inspection, reason='The Hana start owner exited',\n" +
                "                            before_fence=take_lock_before_fence)\n",
            )),
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 27,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_placement_releases_only_a_dead_claim_after_lifecycle_abandonment",
        "scripts/aws_target/hana_box.py",
        Replacement(
            "        try:\n" +
            "            with control_lock(self.directory):\n" +
            "                return self.read_saved_lifecycle()\n",
            "        try:\n" +
            "            lifecycle = self.read_saved_lifecycle()\n" +
            "            with control_lock(self.directory):\n" +
            "                return lifecycle\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 28,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_placement_releases_only_a_dead_claim_after_lifecycle_abandonment",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "                    *, detached_only: bool = False) -> HanaClaimRelease:\n" +
            "    from scripts.aws_target import hana_box as box\n" +
            "\n" +
            "    snapshot = controller.inspect_for_settlement()\n" +
            "    if isinstance(snapshot, HanaUnprovisioned):\n" +
            "        return HanaClaimReleaseRefused('No Hana deployment is available for release')\n" +
            "    if isinstance(snapshot, HanaLifecycleUnavailable):\n" +
            "        return HanaClaimReleaseRefused(f'The Hana lifecycle evidence is unavailable ({snapshot.reason})')\n" +
            "    current = any(claim.execution == execution for claim in snapshot.claims)\n" +
            "    pending = isinstance(snapshot.operation, box.PendingOperation) and snapshot.operation.execution == execution\n" +
            "    if detached_only:\n" +
            "        if current:\n" +
            "            return HanaClaimReleaseRefused('Hana still holds the lifecycle claim')\n" +
            "        if pending or snapshot.state in (box.Lifecycle.STARTING, box.Lifecycle.STOPPING):\n" +
            "            return box.lifecycle_release_block(snapshot.state, snapshot.operation)\n" +
            "    elif not matching and not current:\n" +
            "        return box.lifecycle_release_block(snapshot.state, snapshot.operation) if pending else HanaClaimReleased()\n" +
            "    elif snapshot.claims:\n" +
            "        if len(snapshot.claims) != 1 or not current:\n" +
            "            return HanaClaimReleaseRefused('The Hana lifecycle claim differs from the assignment')\n" +
            "        released = controller.release(execution)\n",
            "                    *, detached_only: bool = False, controller_locked: bool = False) -> HanaClaimRelease:\n" +
            "    from scripts.aws_target import hana_box as box\n" +
            "\n" +
            "    from scripts.aws_target.controller_lock import control_lock\n" +
            "\n" +
            "    if not detached_only and matching and not controller_locked:\n" +
            "        with control_lock(controller.directory):\n" +
            "            return _release_claims(controller, execution, matching, controller_locked=True)\n" +
            "    snapshot = controller.inspect_for_settlement(lock_held=controller_locked)\n" +
            "    if isinstance(snapshot, HanaUnprovisioned):\n" +
            "        return HanaClaimReleaseRefused('No Hana deployment is available for release')\n" +
            "    if isinstance(snapshot, HanaLifecycleUnavailable):\n" +
            "        return HanaClaimReleaseRefused(f'The Hana lifecycle evidence is unavailable ({snapshot.reason})')\n" +
            "    current = any(claim.execution == execution for claim in snapshot.claims)\n" +
            "    pending = isinstance(snapshot.operation, box.PendingOperation) and snapshot.operation.execution == execution\n" +
            "    if detached_only:\n" +
            "        if current:\n" +
            "            return HanaClaimReleaseRefused('Hana still holds the lifecycle claim')\n" +
            "        if pending or snapshot.state in (box.Lifecycle.STARTING, box.Lifecycle.STOPPING):\n" +
            "            return box.lifecycle_release_block(snapshot.state, snapshot.operation)\n" +
            "    elif not matching and not current:\n" +
            "        return box.lifecycle_release_block(snapshot.state, snapshot.operation) if pending else HanaClaimReleased()\n" +
            "    elif snapshot.claims:\n" +
            "        if len(snapshot.claims) != 1 or not current:\n" +
            "            return HanaClaimReleaseRefused('The Hana lifecycle claim differs from the assignment')\n" +
            "        released = controller.release(execution, lock_held=controller_locked)\n",
        ),
        extra_edits=(
            ("scripts/aws_target/hana_box.py", Replacement(
                "from collections.abc import Callable\n",
                "from collections.abc import Callable\n" +
                "from contextlib import nullcontext\n",
            )),
            ("scripts/aws_target/hana_box.py", Replacement(
                "    def inspect_for_settlement(self) -> HanaLifecycleEvidence | HanaUnprovisioned | HanaLifecycleUnavailable:\n" +
                "        \"\"\"Read the lifecycle evidence needed to close an existing claim.\"\"\"\n" +
                "        try:\n" +
                "            with control_lock(self.directory):\n",
                "    def inspect_for_settlement(self, *, lock_held: bool = False\n" +
                "                               ) -> HanaLifecycleEvidence | HanaUnprovisioned | HanaLifecycleUnavailable:\n" +
                "        \"\"\"Read the lifecycle evidence needed to close an existing claim.\"\"\"\n" +
                "        try:\n" +
                "            with (nullcontext() if lock_held else control_lock(self.directory)):\n",
            )),
            ("scripts/aws_target/hana_box.py", Replacement(
                "    def release(self, execution: str) -> HanaClaimRelease:\n" +
                "        \"\"\"Keep unresolved starts owned until lifecycle recovery settles them.\"\"\"\n" +
                "        with control_lock(self.directory):\n",
                "    def release(self, execution: str, *, lock_held: bool = False) -> HanaClaimRelease:\n" +
                "        \"\"\"Keep unresolved starts owned until lifecycle recovery settles them.\"\"\"\n" +
                "        with (nullcontext() if lock_held else control_lock(self.directory)):\n",
            )),
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 32,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_placement_releases_a_dead_claim_after_command_admission_refusal",
        "scripts/aws_target/hana_execution.py",
        Replacement(
            "        released = release_claim()\n" +
            "        if isinstance(released, HanaClaimReleaseRefused):\n" +
            "            return HanaCleanupPending(released.reason, _settled_dispatch(row))\n" +
            "        with _journal_lock(directory, execution):\n",
            "        with _journal_lock(directory, execution):\n" +
            "            released = release_claim()\n" +
            "            if isinstance(released, HanaClaimReleaseRefused):\n" +
            "                return HanaCleanupPending(released.reason, _settled_dispatch(row))\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 33,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_placement_releases_only_a_dead_claim_after_lifecycle_abandonment",
        "scripts/aws_target/hana_execution.py",
        Replacement(
            "        with _journal_lock(directory, execution):\n" +
            "            row = _read_journal(directory, execution)\n" +
            "            row['phase'] = 'settled'\n" +
            "            _save_journal(directory, execution, row)\n" +
            "            return _settled_dispatch(row)\n",
            "        row = _read_journal(directory, execution)\n" +
            "        with _journal_lock(directory, execution):\n" +
            "            row['phase'] = 'settled'\n" +
            "            _save_journal(directory, execution, row)\n" +
            "            return _settled_dispatch(row)\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 34,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_placement_releases_only_a_dead_claim_after_lifecycle_abandonment",
        "scripts/aws_target/hana_execution.py",
        CannotMove("The settled write needs the reread journal row."),
    ),
    MoveSpec(
        "Hana read_evidence", 35,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_placement_releases_only_a_dead_claim_after_lifecycle_abandonment",
        "scripts/aws_target/hana_execution.py",
        Replacement(
            "                             cancelled: bool = False) -> HanaSettlement:\n" +
            "    \"\"\"Close an unpublished claim or resume release of a confirmed admission refusal.\"\"\"\n" +
            "    execution = reference.claim_id\n" +
            "    try:\n" +
            "        with _journal_lock(directory, execution):\n" +
            "            if execution_path(directory, execution).exists():\n" +
            "                row = _read_journal(directory, execution)\n" +
            "                if (_journal_attempt(row) != (reference.episode, reference.attempt)\n" +
            "                        or row.get('kind') != 'unpublished' and (row['command_settled'] is not True\n" +
            "                            or not isinstance(_terminal(row), execution_identity.HanaCommandAdmissionRefused))):\n" +
            "                    return HanaSettlementPending('The Hana attempt already has a command dispatch')\n" +
            "            else:\n" +
            "                refusal = isinstance(reason, execution_identity.HanaCommandAdmissionRefused) and not cancelled\n" +
            "                kind = 'hana_command_admission_refused' if refusal else 'cancelled' if cancelled else 'prelaunch'\n" +
            "                detail = reason if isinstance(reason, str) else reason.reason\n" +
            "                row: dict[str, object] = {'version': 1, 'kind': 'unpublished', 'claim_id': execution,\n" +
            "                    'episode': reference.episode, 'attempt': reference.attempt, 'phase': 'fenced',\n" +
            "                    'evidence': hana_protocol.encode_evidence(execution_identity.ExecutionNotStarted()), 'publication_attempted': False,\n" +
            "                    'command_settled': True, 'outcome': {'kind': kind, 'reason': detail}}\n" +
            "                _save_journal(directory, execution, row)\n" +
            "            if row['phase'] == 'settled':\n" +
            "                return _settled_dispatch(row)\n" +
            "        released = release_claim()\n" +
            "        if isinstance(released, HanaClaimReleaseRefused):\n" +
            "            return HanaCleanupPending(released.reason, _settled_dispatch(row))\n" +
            "        with _journal_lock(directory, execution):\n" +
            "            row = _read_journal(directory, execution)\n" +
            "            row['phase'] = 'settled'\n" +
            "            _save_journal(directory, execution, row)\n" +
            "            return _settled_dispatch(row)\n",
            "                             cancelled: bool = False,\n" +
            "                             before_settled_save: Callable[[], None] = lambda: None) -> HanaSettlement:\n" +
            "    \"\"\"Close an unpublished claim or resume release of a confirmed admission refusal.\"\"\"\n" +
            "    execution = reference.claim_id\n" +
            "    try:\n" +
            "        with _journal_lock(directory, execution):\n" +
            "            if execution_path(directory, execution).exists():\n" +
            "                row = _read_journal(directory, execution)\n" +
            "                if (_journal_attempt(row) != (reference.episode, reference.attempt)\n" +
            "                        or row.get('kind') != 'unpublished' and (row['command_settled'] is not True\n" +
            "                            or not isinstance(_terminal(row), execution_identity.HanaCommandAdmissionRefused))):\n" +
            "                    return HanaSettlementPending('The Hana attempt already has a command dispatch')\n" +
            "            else:\n" +
            "                refusal = isinstance(reason, execution_identity.HanaCommandAdmissionRefused) and not cancelled\n" +
            "                kind = 'hana_command_admission_refused' if refusal else 'cancelled' if cancelled else 'prelaunch'\n" +
            "                detail = reason if isinstance(reason, str) else reason.reason\n" +
            "                row: dict[str, object] = {'version': 1, 'kind': 'unpublished', 'claim_id': execution,\n" +
            "                    'episode': reference.episode, 'attempt': reference.attempt, 'phase': 'fenced',\n" +
            "                    'evidence': hana_protocol.encode_evidence(execution_identity.ExecutionNotStarted()), 'publication_attempted': False,\n" +
            "                    'command_settled': True, 'outcome': {'kind': kind, 'reason': detail}}\n" +
            "                _save_journal(directory, execution, row)\n" +
            "            if row['phase'] == 'settled':\n" +
            "                return _settled_dispatch(row)\n" +
            "        released = release_claim()\n" +
            "        if isinstance(released, HanaClaimReleaseRefused):\n" +
            "            return HanaCleanupPending(released.reason, _settled_dispatch(row))\n" +
            "        with _journal_lock(directory, execution):\n" +
            "            row = _read_journal(directory, execution)\n" +
            "            row['phase'] = 'settled'\n" +
            "            before_settled_save()\n" +
            "            _save_journal(directory, execution, row)\n" +
            "            return _settled_dispatch(row)\n",
        ),
        extra_edits=(
            ("scripts/aws_target/hana_placement_adapter.py", Replacement(
                "                    closed = settle_unpublished_claim(controller.directory, reference, release_claim=release,\n" +
                "                        reason='The Hana start owner exited')\n" +
                "                    if isinstance(closed, HanaSettled):\n" +
                "                        if attached:\n" +
                "                            refreshed = controller.inspect_for_settlement() if resources_held else controller.inspect()\n" +
                "                            if not isinstance(refreshed, box.HanaLifecycleEvidence):\n" +
                "                                return placement.HostEvidenceUnavailable(key, now, 'The Hana lifecycle evidence is unavailable')\n" +
                "                            snapshot = refreshed\n",
                "                    refreshed = None\n" +
                "\n" +
                "                    def refresh_before_save() -> None:\n" +
                "                        nonlocal refreshed\n" +
                "                        if attached:\n" +
                "                            refreshed = controller.inspect_for_settlement() if resources_held else controller.inspect()\n" +
                "\n" +
                "                    closed = settle_unpublished_claim(controller.directory, reference, release_claim=release,\n" +
                "                        reason='The Hana start owner exited', before_settled_save=refresh_before_save)\n" +
                "                    if isinstance(closed, HanaSettled):\n" +
                "                        if attached:\n" +
                "                            if refreshed is None:\n" +
                "                                refresh_before_save()\n" +
                "                            if not isinstance(refreshed, box.HanaLifecycleEvidence):\n" +
                "                                return placement.HostEvidenceUnavailable(key, now, 'The Hana lifecycle evidence is unavailable')\n" +
                "                            snapshot = refreshed\n",
            )),
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 37,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_placement_releases_only_a_dead_claim_after_lifecycle_abandonment",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "        if resources_held:\n" +
            "            return placement.FreshHostEvidence(key, now, '',\n" +
            "                placement.TemporaryExclusion('blocked' if blocked else 'busy'))\n" +
            "    adopted: list[placement.AdoptedProviderClaim] = []\n" +
            "    cleanup: list[placement.RetainedCleanupClaim] = []\n" +
            "    executions: list[tuple[placement.ProviderClaimReference, execution_identity.ExecutionEvidence]] = []\n" +
            "    generation = (generation_text(HanaHostGeneration(snapshot.deployment.deployment,\n" +
            "        snapshot.boot.start_token, snapshot.boot.boot_id)) if isinstance(snapshot.boot, box.VerifiedBoot) else '')\n",
            "        generation = (generation_text(HanaHostGeneration(snapshot.deployment.deployment,\n" +
            "            snapshot.boot.start_token, snapshot.boot.boot_id)) if isinstance(snapshot.boot, box.VerifiedBoot) else '')\n" +
            "        if resources_held:\n" +
            "            return placement.FreshHostEvidence(key, now, '',\n" +
            "                placement.TemporaryExclusion('blocked' if blocked else 'busy'))\n" +
            "    adopted: list[placement.AdoptedProviderClaim] = []\n" +
            "    cleanup: list[placement.RetainedCleanupClaim] = []\n" +
            "    executions: list[tuple[placement.ProviderClaimReference, execution_identity.ExecutionEvidence]] = []\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 41,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_missing_image_digest_excludes_the_box_before_assignment",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The stale-image exit uses the result of the image check."),
    ),
    MoveSpec(
        "Hana read_evidence", 42,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_missing_image_digest_excludes_the_box_before_assignment",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "    eligibility: placement.HostEligibility = placement.AllowedHost()\n" +
            "    if not controller.image_is_current(snapshot.deployment, workload=workload):\n" +
            "        eligibility = placement.FixedExclusion(placement.HANA_IMAGE_STALE)\n" +
            "    elif blocked:\n" +
            "        eligibility = placement.TemporaryExclusion('blocked')\n" +
            "    elif (held or snapshot.claims) and not own_claim:\n" +
            "        eligibility = placement.TemporaryExclusion('busy')\n",
            "    eligibility: placement.HostEligibility = placement.AllowedHost()\n" +
            "    image_current = controller.image_is_current(snapshot.deployment, workload=workload)\n" +
            "    claim_exclusion = ('blocked' if blocked else\n" +
            "                       'busy' if (held or snapshot.claims) and not own_claim else '')\n" +
            "    if not image_current:\n" +
            "        eligibility = placement.FixedExclusion(placement.HANA_IMAGE_STALE)\n" +
            "    elif claim_exclusion:\n" +
            "        eligibility = placement.TemporaryExclusion(claim_exclusion)\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 45,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_distinct_probes_share_one_preview_until_it_expires",
        "scripts/aws_target/hana_spend.py",
        Replacement(
            "        with self.lock:\n" +
            "            workload = configuration.source\n" +
            "            inputs = _preview_inputs(book, account, workload, lifecycle)\n" +
            "            version = inputs[workload]\n",
            "        workload = configuration.source\n" +
            "        inputs = _preview_inputs(book, account, workload, lifecycle)\n" +
            "        with self.lock:\n" +
            "            version = inputs[workload]\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 46,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_distinct_probes_share_one_preview_until_it_expires",
        "scripts/aws_target/hana_spend.py",
        Replacement(
            "            inputs = _preview_inputs(book, account, workload, lifecycle)\n" +
            "            version = inputs[workload]\n" +
            "            current_workload = isinstance(version, _PreviewFileVersion) and version.stamp == configuration.stamp\n" +
            "            now, started = time.time(), time.monotonic()\n" +
            "            saved = self.cached\n" +
            "            if (current_workload and isinstance(saved, _SharedPlacementPreview) and saved.inputs == inputs\n" +
            "                    and saved.checked_at <= now < saved.deadline and started < saved.monotonic_deadline):\n" +
            "                return saved.result\n" +
            "            self.cached = _NoPlacementPreview()\n" +
            "            with conf.diagnostics() as configuration_warnings:\n" +
            "                permit = hana_guest.read_permit_window(configuration)\n" +
            "                settings = _read_start_settings(configuration, enabled=_hana_on(configuration),\n" +
            "                                                permit_max_seconds=permit.permit_max_seconds)\n" +
            "                try:\n" +
            "                    max_age = configuration.whole('preview_max_age_s')\n" +
            "                except conf.Unusable:\n" +
            "                    max_age = 0\n",
            "            with conf.diagnostics() as configuration_warnings:\n" +
            "                permit = hana_guest.read_permit_window(configuration)\n" +
            "                settings = _read_start_settings(configuration, enabled=_hana_on(configuration),\n" +
            "                                                permit_max_seconds=permit.permit_max_seconds)\n" +
            "                try:\n" +
            "                    max_age = configuration.whole('preview_max_age_s')\n" +
            "                except conf.Unusable:\n" +
            "                    max_age = 0\n" +
            "                inputs = _preview_inputs(book, account, workload, lifecycle)\n" +
            "                version = inputs[workload]\n" +
            "                current_workload = isinstance(version, _PreviewFileVersion) and version.stamp == configuration.stamp\n" +
            "                now, started = time.time(), time.monotonic()\n" +
            "                saved = self.cached\n" +
            "                if (current_workload and isinstance(saved, _SharedPlacementPreview) and saved.inputs == inputs\n" +
            "                        and saved.checked_at <= now < saved.deadline and started < saved.monotonic_deadline):\n" +
            "                    return saved.result\n" +
            "                self.cached = _NoPlacementPreview()\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 47,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_preview_does_not_cache_a_budget_recovered_from_git",
        "scripts/aws_target/hana_spend.py",
        Replacement(
            "                try:\n" +
            "                    max_age = configuration.whole('preview_max_age_s')\n" +
            "                except conf.Unusable:\n" +
            "                    max_age = 0\n" +
            "                result = HanaSpending(book, account, settings).preview_start(int(now), int(now) + settings.permit_max_seconds)\n" +
            "            # Git recovery emits a warning and can change without a live file change.\n" +
            "            if (current_workload and max_age > 0 and not configuration_warnings\n" +
            "                    and inputs == _preview_inputs(book, account, workload, lifecycle)):\n" +
            "                self.cached = _SharedPlacementPreview(inputs, result, now, now + max_age, started + max_age)\n" +
            "            return result\n" +
            "\n" +
            "\n" +
            "_placement_preview = _PlacementPreview()\n" +
            "\n" +
            "\n" +
            "def preview_placement_start(book: ledger.CostLedger, account: Path, configuration: conf.ConfigRead, lifecycle: Path\n" +
            "                            ) -> StartAffordable | PermitRefused:\n" +
            "    \"\"\"Project eligibility for a stopped Hana box.\"\"\"\n" +
            "    return _placement_preview.read(book, account, configuration, lifecycle)\n" +
            "\n" +
            "\n" +
            "class HanaSpending[Settings: StartPermitSettings]:\n" +
            "    \"\"\"Serialize permits and lifecycle evidence with the account ledger.\"\"\"\n" +
            "\n" +
            "    def __init__(self, book: ledger.CostLedger, account_settings: Path, settings: Settings):\n" +
            "        self.book: ledger.CostLedger = book\n" +
            "        self.account_settings: Path = account_settings\n" +
            "        self.settings: Settings = settings\n" +
            "\n" +
            "    def _check(self, state: ledger.LedgerEvidence, now: int, *, placement_preview: bool = False\n" +
            "               ) -> PermitRefused | ledger.SpendingAllowed:\n" +
            "        assess = self.book.placement_spending_preview if placement_preview else self.book.spending_decision\n" +
            "        decision = assess(state, self.account_settings, now)\n" +
            "        if not isinstance(decision, ledger.SpendingAllowed):\n" +
            "            return PermitRefused(decision.reason)\n" +
            "        policy = decision.evidence.policy\n" +
            "        if isinstance(policy, ledger.SpendingPolicyUnavailable):\n" +
            "            return PermitRefused(policy.reason)\n" +
            "        daily, _monthly = ledger.spending_periods(ledger.hana_intervals(\n" +
            "            state, now, policy.box_minimum_seconds, reserve=True), ZoneInfo('UTC'))\n" +
            "        today = datetime.fromtimestamp(now, ZoneInfo('UTC')).date().isoformat()\n" +
            "        if any(usd > self.settings.daily_budget_usd for day, usd in daily.items() if day >= today):\n" +
            "            return PermitRefused('hana_daily_budget_usd')\n" +
            "        return decision\n" +
            "\n" +
            "    def reserve_storage(self, now: int) -> StorageReserved | PermitRefused:\n" +
            "        \"\"\"Reserve retained storage before provisioning the box.\"\"\"\n" +
            "        if not self.settings.enabled:\n" +
            "            return PermitRefused('Hana is disabled')\n" +
            "        with self.book.transaction() as state:\n" +
            "            for row in state.hana_storage:\n" +
            "                if isinstance(row.state, ledger.HanaExposureOpen):\n" +
            "                    decision = self._check(state, now)\n" +
            "                    return decision if isinstance(decision, PermitRefused) else StorageReserved(row)\n" +
            "            proposed = ledger.HanaStorageExposure(now, self.settings.storage_usd_per_month)\n" +
            "            candidate = replace(state, hana_storage=[*state.hana_storage, proposed])\n" +
            "            decision = self._check(candidate, now)\n" +
            "            if isinstance(decision, PermitRefused):\n" +
            "                return decision\n" +
            "            state.hana_storage = candidate.hana_storage\n" +
            "            return StorageReserved(proposed)\n" +
            "\n" +
            "    def reserve_setup(self, now: int, expires: int, *, expected_generation: int = 0,\n" +
            "                      before_commit: Callable[[ledger.HanaComputeExposure], None] | None = None\n" +
            "                      ) -> StartReserved | PermitRefused:\n" +
            "        \"\"\"Reserve or extend setup without a permit.\"\"\"\n" +
            "        return self._reserve_compute(now, expires, expected_generation=expected_generation, approved_setup=True,\n" +
            "                                     before_commit=before_commit)\n" +
            "\n" +
            "    def record_setup_instance_type(self, generation: int, instance_type: str) -> None:\n" +
            "        \"\"\"Set the machine type on the exposure for the launched instance.\"\"\"\n" +
            "        with self.book.transaction() as state:\n" +
            "            state.hana_compute = [replace(row, instance_type=instance_type)\n" +
            "                                  if row.generation == generation else row for row in state.hana_compute]\n" +
            "\n" +
            "    def close_setup(self, now: int, generation: int) -> None:\n" +
            "        \"\"\"Close the compute reservation for this approved setup.\"\"\"\n" +
            "        with self.book.transaction() as state:\n" +
            "            state.hana_compute = [replace(row, state=ledger.HanaExposureClosed(now))\n" +
            "                                  if row.generation == generation and isinstance(row.state, ledger.HanaExposureOpen)\n" +
            "                                  else row for row in state.hana_compute]\n" +
            "\n" +
            "    def _provisioned_instance_type(self) -> str:\n" +
            "        path = _setup_record_path(self.book)\n" +
            "        try:\n" +
            "            saved = remote.read_record(path)\n" +
            "        except FileNotFoundError:\n" +
            "            return self.settings.instance_type\n" +
            "        if saved.get('instance') and 'instance_type' in saved:\n" +
            "            return ledger.text(saved, 'instance_type')\n" +
            "        return self.settings.instance_type\n" +
            "\n" +
            "    def reserve_start(self, now: int, expires: int) -> StartReserved | PermitRefused:\n" +
            "        \"\"\"Reserve a demand start before its boot identity exists.\"\"\"\n" +
            "        return self._reserve_compute(now, expires, expected_generation=0)\n" +
            "\n" +
            "    def preview_start(self, now: int, expires: int) -> StartAffordable | PermitRefused:\n" +
            "        \"\"\"Check the same projected exposure without changing account evidence.\"\"\"\n" +
            "        if not self.settings.enabled:\n" +
            "            return PermitRefused('Hana is disabled')\n" +
            "        if type(now) is not int or type(expires) is not int or now < 0 or not 0 < expires - now <= self.settings.permit_max_seconds:\n" +
            "            return PermitRefused('The permit deadline is outside its renewal window')\n",
            "                max_age = 0\n" +
            "\n" +
            "                def read_preview_age() -> None:\n" +
            "                    nonlocal max_age\n" +
            "                    try:\n" +
            "                        max_age = configuration.whole('preview_max_age_s')\n" +
            "                    except conf.Unusable:\n" +
            "                        pass\n" +
            "\n" +
            "                spending = HanaSpending(book, account, settings)\n" +
            "                spending.after_validation = read_preview_age\n" +
            "                result = spending.preview_start(int(now), int(now) + settings.permit_max_seconds)\n" +
            "            # Git recovery emits a warning and can change without a live file change.\n" +
            "            if (current_workload and max_age > 0 and not configuration_warnings\n" +
            "                    and inputs == _preview_inputs(book, account, workload, lifecycle)):\n" +
            "                self.cached = _SharedPlacementPreview(inputs, result, now, now + max_age, started + max_age)\n" +
            "            return result\n" +
            "\n" +
            "\n" +
            "_placement_preview = _PlacementPreview()\n" +
            "\n" +
            "\n" +
            "def preview_placement_start(book: ledger.CostLedger, account: Path, configuration: conf.ConfigRead, lifecycle: Path\n" +
            "                            ) -> StartAffordable | PermitRefused:\n" +
            "    \"\"\"Project eligibility for a stopped Hana box.\"\"\"\n" +
            "    return _placement_preview.read(book, account, configuration, lifecycle)\n" +
            "\n" +
            "\n" +
            "class HanaSpending[Settings: StartPermitSettings]:\n" +
            "    \"\"\"Serialize permits and lifecycle evidence with the account ledger.\"\"\"\n" +
            "\n" +
            "    def __init__(self, book: ledger.CostLedger, account_settings: Path, settings: Settings):\n" +
            "        self.book: ledger.CostLedger = book\n" +
            "        self.account_settings: Path = account_settings\n" +
            "        self.settings: Settings = settings\n" +
            "        self.after_validation: Callable[[], None] | None = None\n" +
            "\n" +
            "    def _check(self, state: ledger.LedgerEvidence, now: int, *, placement_preview: bool = False\n" +
            "               ) -> PermitRefused | ledger.SpendingAllowed:\n" +
            "        assess = self.book.placement_spending_preview if placement_preview else self.book.spending_decision\n" +
            "        decision = assess(state, self.account_settings, now)\n" +
            "        if not isinstance(decision, ledger.SpendingAllowed):\n" +
            "            return PermitRefused(decision.reason)\n" +
            "        policy = decision.evidence.policy\n" +
            "        if isinstance(policy, ledger.SpendingPolicyUnavailable):\n" +
            "            return PermitRefused(policy.reason)\n" +
            "        daily, _monthly = ledger.spending_periods(ledger.hana_intervals(\n" +
            "            state, now, policy.box_minimum_seconds, reserve=True), ZoneInfo('UTC'))\n" +
            "        today = datetime.fromtimestamp(now, ZoneInfo('UTC')).date().isoformat()\n" +
            "        if any(usd > self.settings.daily_budget_usd for day, usd in daily.items() if day >= today):\n" +
            "            return PermitRefused('hana_daily_budget_usd')\n" +
            "        return decision\n" +
            "\n" +
            "    def reserve_storage(self, now: int) -> StorageReserved | PermitRefused:\n" +
            "        \"\"\"Reserve retained storage before provisioning the box.\"\"\"\n" +
            "        if not self.settings.enabled:\n" +
            "            return PermitRefused('Hana is disabled')\n" +
            "        with self.book.transaction() as state:\n" +
            "            for row in state.hana_storage:\n" +
            "                if isinstance(row.state, ledger.HanaExposureOpen):\n" +
            "                    decision = self._check(state, now)\n" +
            "                    return decision if isinstance(decision, PermitRefused) else StorageReserved(row)\n" +
            "            proposed = ledger.HanaStorageExposure(now, self.settings.storage_usd_per_month)\n" +
            "            candidate = replace(state, hana_storage=[*state.hana_storage, proposed])\n" +
            "            decision = self._check(candidate, now)\n" +
            "            if isinstance(decision, PermitRefused):\n" +
            "                return decision\n" +
            "            state.hana_storage = candidate.hana_storage\n" +
            "            return StorageReserved(proposed)\n" +
            "\n" +
            "    def reserve_setup(self, now: int, expires: int, *, expected_generation: int = 0,\n" +
            "                      before_commit: Callable[[ledger.HanaComputeExposure], None] | None = None\n" +
            "                      ) -> StartReserved | PermitRefused:\n" +
            "        \"\"\"Reserve or extend setup without a permit.\"\"\"\n" +
            "        return self._reserve_compute(now, expires, expected_generation=expected_generation, approved_setup=True,\n" +
            "                                     before_commit=before_commit)\n" +
            "\n" +
            "    def record_setup_instance_type(self, generation: int, instance_type: str) -> None:\n" +
            "        \"\"\"Set the machine type on the exposure for the launched instance.\"\"\"\n" +
            "        with self.book.transaction() as state:\n" +
            "            state.hana_compute = [replace(row, instance_type=instance_type)\n" +
            "                                  if row.generation == generation else row for row in state.hana_compute]\n" +
            "\n" +
            "    def close_setup(self, now: int, generation: int) -> None:\n" +
            "        \"\"\"Close the compute reservation for this approved setup.\"\"\"\n" +
            "        with self.book.transaction() as state:\n" +
            "            state.hana_compute = [replace(row, state=ledger.HanaExposureClosed(now))\n" +
            "                                  if row.generation == generation and isinstance(row.state, ledger.HanaExposureOpen)\n" +
            "                                  else row for row in state.hana_compute]\n" +
            "\n" +
            "    def _provisioned_instance_type(self) -> str:\n" +
            "        path = _setup_record_path(self.book)\n" +
            "        try:\n" +
            "            saved = remote.read_record(path)\n" +
            "        except FileNotFoundError:\n" +
            "            return self.settings.instance_type\n" +
            "        if saved.get('instance') and 'instance_type' in saved:\n" +
            "            return ledger.text(saved, 'instance_type')\n" +
            "        return self.settings.instance_type\n" +
            "\n" +
            "    def reserve_start(self, now: int, expires: int) -> StartReserved | PermitRefused:\n" +
            "        \"\"\"Reserve a demand start before its boot identity exists.\"\"\"\n" +
            "        return self._reserve_compute(now, expires, expected_generation=0)\n" +
            "\n" +
            "    def preview_start(self, now: int, expires: int) -> StartAffordable | PermitRefused:\n" +
            "        \"\"\"Check the same projected exposure without changing account evidence.\"\"\"\n" +
            "        refusal: PermitRefused | None = None\n" +
            "        if not self.settings.enabled:\n" +
            "            refusal = PermitRefused('Hana is disabled')\n" +
            "        elif type(now) is not int or type(expires) is not int or now < 0 or not 0 < expires - now <= self.settings.permit_max_seconds:\n" +
            "            refusal = PermitRefused('The permit deadline is outside its renewal window')\n" +
            "        if self.after_validation is not None:\n" +
            "            self.after_validation()\n" +
            "        if refusal is not None:\n" +
            "            return refusal\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 49,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_spending_preview_matches_reservation_without_saving",
        "scripts/aws_target/ledger.py",
        Replacement(
            "            fcntl.flock(lock, fcntl.LOCK_EX)\n" +
            "            try:\n" +
            "                state = self._read() if self.path.exists() else LedgerEvidence()\n" +
            "                yield state\n",
            "            try:\n" +
            "                state = self._read() if self.path.exists() else LedgerEvidence()\n" +
            "                fcntl.flock(lock, fcntl.LOCK_EX)\n" +
            "                yield state\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 50,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_spending_preview_matches_reservation_without_saving",
        "scripts/aws_target/ledger.py",
        CannotMove("The projection needs the ledger state and its active compute evidence."),
    ),
    MoveSpec(
        "Hana read_evidence", 51,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_ledger_change_refreshes_an_allowed_preview",
        "scripts/aws_target/hana_spend.py",
        Replacement(
            "                result = HanaSpending(book, account, settings).preview_start(int(now), int(now) + settings.permit_max_seconds)\n" +
            "            # Git recovery emits a warning and can change without a live file change.\n" +
            "            if (current_workload and max_age > 0 and not configuration_warnings\n" +
            "                    and inputs == _preview_inputs(book, account, workload, lifecycle)):\n",
            "                inputs_match = (current_workload and max_age > 0\n" +
            "                                and inputs == _preview_inputs(book, account, workload, lifecycle))\n" +
            "                result = HanaSpending(book, account, settings).preview_start(int(now), int(now) + settings.permit_max_seconds)\n" +
            "            # Git recovery emits a warning and can change without a live file change.\n" +
            "            if inputs_match and not configuration_warnings:\n",
        ),
    ),
    MoveSpec(
        "Hana read_evidence", 53,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_refusal_is_shared_until_spending_configuration_changes",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("Publication ends the entry point. There is no later machine step."),
    ),
    MoveSpec(
        "Hana fixed_policy", 1,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_disabled_and_wrong_repository_create_no_provider_calls",
        "scripts/aws_target/hana_placement.py",
        CannotMove("The route reader takes the parsed workload from this read."),
    ),
    MoveSpec(
        "Hana fixed_policy", 2,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_disabled_and_wrong_repository_create_no_provider_calls",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The off exit needs the parsed switch result."),
    ),
    MoveSpec(
        "Hana fixed_policy", 3,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_disabled_and_wrong_repository_create_no_provider_calls",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "    if isinstance(settings, DisabledHanaRoute):\n" +
            "        return HanaStepRefused('off')\n" +
            "    identity = eligibility.repository_identity(Path(repository))\n",
            "    identity = eligibility.repository_identity(Path(repository))\n" +
            "    if isinstance(settings, DisabledHanaRoute):\n" +
            "        return HanaStepRefused('off')\n",
        ),
    ),
    MoveSpec(
        "Hana fixed_policy", 4,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_disabled_and_wrong_repository_create_no_provider_calls",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The repository exit needs the resolved identity."),
    ),
    MoveSpec(
        "Hana fixed_policy", 5,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_disabled_and_wrong_repository_create_no_provider_calls",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "    if isinstance(identity, eligibility.UnknownRepository) or identity.key != settings.repository_key:\n" +
            "        return HanaStepRefused('repo')\n" +
            "    if kind not in settings.kinds:\n",
            "    command_refused = kind not in settings.kinds\n" +
            "    if isinstance(identity, eligibility.UnknownRepository) or identity.key != settings.repository_key:\n" +
            "        return HanaStepRefused('repo')\n" +
            "    if command_refused:\n",
        ),
    ),
    MoveSpec(
        "Hana fixed_policy", 6,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_mend_and_unreadable_journals_refuse_evidence",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("This check completes the policy decision. There is no later machine step."),
    ),
    MoveSpec(
        "GPU gpu_step", 1,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_refuses_when_setup_is_off_or_missing_a_type",
        "scripts/aws_target/hana_placement.py",
        CannotMove("The repository refusal reads the selected workload settings."),
    ),
    MoveSpec(
        "GPU gpu_step", 4,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_admits_only_the_pinned_configured_test_in_one_slot",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "    if kind != 'test' or not targets or (command and not any(\n" +
            "            gpu_command_matches(command, package, test) for test in targets)):\n" +
            "        return placement.FixedExclusion(GPU_SELECTION_REQUIRED)\n" +
            "    setup = gpu_setup(transport, configuration=settings)\n",
            "    setup_error: Exception | None = None\n" +
            "    try:\n" +
            "        setup = gpu_setup(transport, configuration=settings)\n" +
            "    except (OSError, ValueError, KeyError) as error:\n" +
            "        setup_error = error\n" +
            "    if kind != 'test' or not targets or (command and not any(\n" +
            "            gpu_command_matches(command, package, test) for test in targets)):\n" +
            "        return placement.FixedExclusion(GPU_SELECTION_REQUIRED)\n" +
            "    if setup_error is not None:\n" +
            "        raise setup_error\n",
        ),
    ),
    MoveSpec(
        "GPU gpu_step", 5,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_admits_only_the_pinned_configured_test_in_one_slot",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The setup result completes the decision. There is no later machine step."),
    ),
    MoveSpec(
        "GPU gpu_setup", 1,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_refuses_when_setup_is_off_or_missing_a_type",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The switch refusal needs the configured switch result."),
    ),
    MoveSpec(
        "GPU gpu_setup", 3,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_refuses_when_setup_is_off_or_missing_a_type",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "        if settings.text('hana_gpu_route_enabled') != 'on':\n" +
            "            return HanaStepRefused(GPU_SETUP_REQUIRED)\n" +
            "        sizes = tuple(settings.words('hana_gpu_instance_types'))\n" +
            "        record = claim_state.read_json_object(ssh_target_state_directory('aws') / 'gate-deployment.json')\n",
            "        setup_error: Exception | None = None\n" +
            "        try:\n" +
            "            sizes = tuple(settings.words('hana_gpu_instance_types'))\n" +
            "            record = claim_state.read_json_object(ssh_target_state_directory('aws') / 'gate-deployment.json')\n" +
            "        except (OSError, ValueError) as error:\n" +
            "            setup_error = error\n" +
            "        if settings.text('hana_gpu_route_enabled') != 'on':\n" +
            "            return HanaStepRefused(GPU_SETUP_REQUIRED)\n" +
            "        if setup_error is not None:\n" +
            "            raise setup_error\n",
        ),
    ),
    MoveSpec(
        "GPU gpu_setup", 4,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_refuses_when_setup_is_off_or_missing_a_type",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The setup result needs the sizes and the deployment grant."),
    ),
    MoveSpec(
        "GPU gpu_setup", 5,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_refuses_when_setup_is_off_or_missing_a_type",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("This exit completes setup. There is no later machine step."),
    ),
    MoveSpec(
        "GPU read_gpu_evidence", 4,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_reconciled_termination_releases_the_retained_slot",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The state lock needs the resolved target directory."),
    ),
    MoveSpec(
        "GPU read_gpu_evidence", 5,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_reconciled_termination_releases_the_retained_slot",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "    with claim_state.locked(paths.lock):\n" +
            "        for held in claim_state.read_claims(paths):\n",
            "    claims = claim_state.read_claims(paths)\n" +
            "    with claim_state.locked(paths.lock):\n" +
            "        for held in claims:\n",
        ),
    ),
    MoveSpec(
        "GPU read_gpu_evidence", 6,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_reconciled_termination_releases_the_retained_slot",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The process read needs the holder PID from the decoded claim."),
    ),
    MoveSpec(
        "GPU read_gpu_evidence", 7,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_reconciled_termination_releases_the_retained_slot",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "            running = process_start.process_start(record['pid'])\n" +
            "            if (not isinstance(running, process_start.Unreadable)\n" +
            "                    and running != process_start.Started(record['proc_start'])\n" +
            "                    and (not record.get('cleanup_pending') or gpu_size_trial.assigned_gpu_cleanup_confirmed(record['claim_id']))):\n",
            "            cleanup_confirmed = (not record.get('cleanup_pending')\n" +
            "                                 or gpu_size_trial.assigned_gpu_cleanup_confirmed(record['claim_id']))\n" +
            "            running = process_start.process_start(record['pid'])\n" +
            "            if (not isinstance(running, process_start.Unreadable)\n" +
            "                    and running != process_start.Started(record['proc_start'])\n" +
            "                    and cleanup_confirmed):\n",
        ),
    ),
    MoveSpec(
        "GPU read_gpu_evidence", 8,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_reconciled_termination_releases_the_retained_slot",
        "scripts/aws_target/gpu_size_trial.py",
        Replacement(
            "    try:\n" +
            "        if read_json(cleanup_receipt(trial_root() / trial)) == {'trial': trial}:\n" +
            "            return True\n" +
            "    except (OSError, ValueError):\n" +
            "        pass\n" +
            "\n" +
            "    directory = ssh_target_state_directory('aws')\n" +
            "    try:\n" +
            "        with (directory / 'gpu-size-trial/controller.lock').open('rb') as lock:\n" +
            "            # The worker holds this lock across regional retries.\n" +
            "            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)\n" +
            "            rows = [row for row in ledger.CostLedger(directory).read_snapshot().gate_reservations\n" +
            "                    if isinstance(row.trial, ledger.GateTrialBudget) and row.trial.trial_id == trial]\n" +
            "            return bool(rows) and all(not ledger.gate_is_open(row) for row in rows)\n" +
            "    except (OSError, ledger.LedgerUnavailable):\n" +
            "        return False\n",
            "    directory = ssh_target_state_directory('aws')\n" +
            "    with ExitStack() as held:\n" +
            "        try:\n" +
            "            lock = held.enter_context((directory / 'gpu-size-trial/controller.lock').open('rb'))\n" +
            "            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)\n" +
            "            locked = True\n" +
            "        except OSError:\n" +
            "            locked = False\n" +
            "        try:\n" +
            "            if read_json(cleanup_receipt(trial_root() / trial)) == {'trial': trial}:\n" +
            "                return True\n" +
            "        except (OSError, ValueError):\n" +
            "            pass\n" +
            "        if not locked:\n" +
            "            return False\n" +
            "        try:\n" +
            "            rows = [row for row in ledger.CostLedger(directory).read_snapshot().gate_reservations\n" +
            "                    if isinstance(row.trial, ledger.GateTrialBudget) and row.trial.trial_id == trial]\n" +
            "            return bool(rows) and all(not ledger.gate_is_open(row) for row in rows)\n" +
            "        except (OSError, ledger.LedgerUnavailable):\n" +
            "            return False\n",
        ),
    ),
    MoveSpec(
        "GPU read_gpu_evidence", 9,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_reconciled_termination_releases_the_retained_slot",
        "scripts/aws_target/gpu_size_trial.py",
        Replacement(
            "        with (directory / 'gpu-size-trial/controller.lock').open('rb') as lock:\n" +
            "            # The worker holds this lock across regional retries.\n" +
            "            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)\n" +
            "            rows = [row for row in ledger.CostLedger(directory).read_snapshot().gate_reservations\n" +
            "                    if isinstance(row.trial, ledger.GateTrialBudget) and row.trial.trial_id == trial]\n" +
            "            return bool(rows) and all(not ledger.gate_is_open(row) for row in rows)\n",
            "        rows = [row for row in ledger.CostLedger(directory).read_snapshot().gate_reservations\n" +
            "                if isinstance(row.trial, ledger.GateTrialBudget) and row.trial.trial_id == trial]\n" +
            "        with (directory / 'gpu-size-trial/controller.lock').open('rb') as lock:\n" +
            "            # The worker holds this lock across regional retries.\n" +
            "            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)\n" +
            "            return bool(rows) and all(not ledger.gate_is_open(row) for row in rows)\n",
        ),
    ),
    MoveSpec(
        "GPU read_gpu_evidence", 10,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_reconciled_termination_releases_the_retained_slot",
        "scripts/aws_target/gpu_size_trial.py",
        CannotMove("The deletion needs the exact cleanup decision from the ledger."),
    ),
    MoveSpec(
        "GPU read_gpu_evidence", 11,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_reconciled_termination_releases_the_retained_slot",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "            if (not isinstance(running, process_start.Unreadable)\n" +
            "                    and running != process_start.Started(record['proc_start'])\n" +
            "                    and (not record.get('cleanup_pending') or gpu_size_trial.assigned_gpu_cleanup_confirmed(record['claim_id']))):\n" +
            "                held.path.unlink()\n" +
            "                continue\n" +
            "            reference = placement.ProviderClaimReference('ssh', destination.target, held.scope,\n" +
            "                record['claim_id'], record['episode'], record['attempt'])\n",
            "            reference = placement.ProviderClaimReference('ssh', destination.target, held.scope,\n" +
            "                record['claim_id'], record['episode'], record['attempt'])\n" +
            "            if (not isinstance(running, process_start.Unreadable)\n" +
            "                    and running != process_start.Started(record['proc_start'])\n" +
            "                    and (not record.get('cleanup_pending') or gpu_size_trial.assigned_gpu_cleanup_confirmed(record['claim_id']))):\n" +
            "                held.path.unlink()\n" +
            "                continue\n",
        ),
    ),
    MoveSpec(
        "GPU read_gpu_evidence", 12,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_reconciled_termination_releases_the_retained_slot",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "    with claim_state.locked(paths.lock):\n" +
            "        for held in claim_state.read_claims(paths):\n" +
            "            record = held.record\n" +
            "            running = process_start.process_start(record['pid'])\n" +
            "            if (not isinstance(running, process_start.Unreadable)\n" +
            "                    and running != process_start.Started(record['proc_start'])\n" +
            "                    and (not record.get('cleanup_pending') or gpu_size_trial.assigned_gpu_cleanup_confirmed(record['claim_id']))):\n" +
            "                held.path.unlink()\n" +
            "                continue\n" +
            "            reference = placement.ProviderClaimReference('ssh', destination.target, held.scope,\n" +
            "                record['claim_id'], record['episode'], record['attempt'])\n" +
            "            if record.get('cleanup_pending'):\n" +
            "                cleanup.append(placement.RetainedCleanupClaim(reference, 'Hana GPU cleanup is pending'))\n" +
            "            elif 'remote_host' in record:\n" +
            "                sid = record['submitting_session']\n" +
            "                adopted.append(placement.AdoptedProviderClaim(reference,\n" +
            "                    placement.ClaimHolderIdentity(store.host_name(), record['pid'], record['proc_start']),\n" +
            "                    OwningSession(sid) if sid else NoOwningSession(), record['remote_host'],\n" +
            "                    record.get('instance_generation', '')))\n" +
            "    if isinstance(policy, placement.AllowedHost):\n" +
            "        if not isinstance(mac_test.blocking_claim_block(paths, request.constraints.session), mac_test.NoMacBlock):\n",
            "    allowed = isinstance(policy, placement.AllowedHost)\n" +
            "    blocked = allowed and not isinstance(\n" +
            "        mac_test.blocking_claim_block(paths, request.constraints.session), mac_test.NoMacBlock)\n" +
            "    with claim_state.locked(paths.lock):\n" +
            "        for held in claim_state.read_claims(paths):\n" +
            "            record = held.record\n" +
            "            running = process_start.process_start(record['pid'])\n" +
            "            if (not isinstance(running, process_start.Unreadable)\n" +
            "                    and running != process_start.Started(record['proc_start'])\n" +
            "                    and (not record.get('cleanup_pending') or gpu_size_trial.assigned_gpu_cleanup_confirmed(record['claim_id']))):\n" +
            "                held.path.unlink()\n" +
            "                continue\n" +
            "            reference = placement.ProviderClaimReference('ssh', destination.target, held.scope,\n" +
            "                record['claim_id'], record['episode'], record['attempt'])\n" +
            "            if record.get('cleanup_pending'):\n" +
            "                cleanup.append(placement.RetainedCleanupClaim(reference, 'Hana GPU cleanup is pending'))\n" +
            "            elif 'remote_host' in record:\n" +
            "                sid = record['submitting_session']\n" +
            "                adopted.append(placement.AdoptedProviderClaim(reference,\n" +
            "                    placement.ClaimHolderIdentity(store.host_name(), record['pid'], record['proc_start']),\n" +
            "                    OwningSession(sid) if sid else NoOwningSession(), record['remote_host'],\n" +
            "                    record.get('instance_generation', '')))\n" +
            "    if allowed:\n" +
            "        if blocked:\n",
        ),
    ),
    MoveSpec(
        "GPU read_gpu_evidence", 14,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_reconciled_termination_releases_the_retained_slot",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("Publication ends this path. There is no later machine step."),
    ),
    MoveSpec(
        "SSH dispatch", 1,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_explicit_session_keeps_the_block_exemption_out_of_the_environment",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "    session = claim_state.submitting_session(session)\n" +
            "    from scripts.aws_target import hana_placement, hana_placement_adapter\n" +
            "    from scripts.build_targets import target_config\n" +
            "\n" +
            "    settings = conf.read(target.settings) if isinstance(configuration, conf.UseConfiguredValue) else configuration\n",
            "    settings = conf.read(target.settings) if isinstance(configuration, conf.UseConfiguredValue) else configuration\n" +
            "    session = claim_state.submitting_session(session)\n" +
            "    from scripts.aws_target import hana_placement, hana_placement_adapter\n" +
            "    from scripts.build_targets import target_config\n" +
            "\n",
        ),
    ),
    MoveSpec(
        "SSH dispatch", 2,
        "scripts.build_targets.test_build_targets.FolderInvocationTests.test_verify_commands_open_each_config_once",
        "scripts/build_targets/build_targets.py",
        CannotMove("Transport lookup takes the configuration returned by this read."),
    ),
    MoveSpec(
        "SSH dispatch", 3,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_transport_selects_hana_without_ssh_settings",
        "scripts/build_targets/build_targets.py",
        CannotMove("The routing and pin exits apply only to the selected transport."),
    ),
    MoveSpec(
        "SSH dispatch", 11,
        "scripts.build_targets.test_build_targets.StatusTests.test_hana_status_and_eligibility_report_a_resource_hold_as_busy",
        "scripts/build_targets/build_targets.py",
        CannotMove("The recovery and busy exits have no deployment for the image read."),
    ),
    MoveSpec(
        "SSH dispatch", 14,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_mac_eligibility_uses_its_first_capacity_answer_during_recovery",
        "scripts/build_targets/build_targets.py",
        CannotMove("The ordinary Linux configuration read belongs to the other branch."),
    ),
    MoveSpec(
        "Linux target eligibility", 1,
        "scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_linux_only_work_keeps_linux_capacity_without_a_mac",
        "scripts/build_targets/build_targets.py",
        CannotMove("The policy lookup uses the selected configuration."),
    ),
    MoveSpec(
        "Linux target eligibility", 4,
        "scripts.build_queue.test_placement.PlacementTests.test_client_and_service_recover_the_same_linux_policy",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "    for step in eligibility.remote_step_kinds(kind):\n" +
            "        policy = eligibility.mac_step_eligibility(config, repo_root, package,\n" +
            "            remote_verb(cast(StepKind, step)), target.name, kind=step)\n" +
            "        if isinstance(policy, eligibility.IneligibleMacStep):\n" +
            "            return ExcludedTarget(target, policy.reason)\n" +
            "    paths = mac_test.state_paths(target.name)\n",
            "    paths = mac_test.state_paths(target.name)\n" +
            "    for step in eligibility.remote_step_kinds(kind):\n" +
            "        policy = eligibility.mac_step_eligibility(config, repo_root, package,\n" +
            "            remote_verb(cast(StepKind, step)), target.name, kind=step)\n" +
            "        if isinstance(policy, eligibility.IneligibleMacStep):\n" +
            "            return ExcludedTarget(target, policy.reason)\n",
        ),
    ),
    MoveSpec(
        "Linux target eligibility", 5,
        "scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_linux_only_work_keeps_linux_capacity_without_a_mac",
        "scripts/build_targets/build_targets.py",
        CannotMove("free_now takes the resolved state paths as input."),
    ),
    MoveSpec(
        "Linux target eligibility", 6,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_version_decline_stays_repository_specific_after_backoff_expires",
        "scripts/build_targets/build_targets.py",
        CannotMove("The recovery start needs the capacity answer from free_now."),
    ),
    MoveSpec(
        "Linux target eligibility", 7,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_new_step_copies_the_tree_and_deduplicates_the_probe",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "    if new_step and not isinstance(selection, Pinned) and answer == \"bad\":\n" +
            "        start_probe_recovery(target, repo_root, package, kind)\n" +
            "    if answer not in (\"free\", \"bad\"):\n" +
            "        return ExcludedTarget(target, answer)\n" +
            "    if answer == \"bad\":\n" +
            "        return EligibleTarget(target)\n",
            "    if answer not in (\"free\", \"bad\"):\n" +
            "        return ExcludedTarget(target, answer)\n" +
            "    if answer == \"bad\":\n" +
            "        eligible = EligibleTarget(target)\n" +
            "        if new_step and not isinstance(selection, Pinned):\n" +
            "            start_probe_recovery(target, repo_root, package, kind)\n" +
            "        return eligible\n",
        ),
    ),
    MoveSpec(
        "Linux target eligibility", 8,
        "scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_occupied_repository_excludes_target_before_ssh",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "    if answer not in (\"free\", \"bad\"):\n" +
            "        return ExcludedTarget(target, answer)\n" +
            "    if answer == \"bad\":\n" +
            "        return EligibleTarget(target)\n",
            "    eligible = EligibleTarget(target) if answer == \"bad\" else None\n" +
            "    if answer not in (\"free\", \"bad\"):\n" +
            "        return ExcludedTarget(target, answer)\n" +
            "    if eligible is not None:\n" +
            "        return eligible\n",
        ),
    ),
    MoveSpec(
        "Linux target eligibility", 9,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_pinned_eligibility_repeated_in_a_wait_starts_no_recovery",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "    if answer == \"bad\":\n" +
            "        return EligibleTarget(target)\n" +
            "    from scripts.mac_test import offload\n" +
            "\n" +
            "    probe_settings = eligibility.probe_settings(config) if isinstance(config, conf.ConfigRead) else config\n",
            "    from scripts.mac_test import offload\n" +
            "\n" +
            "    probe_settings = eligibility.probe_settings(config) if isinstance(config, conf.ConfigRead) else config\n" +
            "    if answer == \"bad\":\n" +
            "        return EligibleTarget(target)\n",
        ),
    ),
    MoveSpec(
        "Linux target eligibility", 10,
        "scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_linux_only_work_keeps_linux_capacity_without_a_mac",
        "scripts/build_targets/build_targets.py",
        CannotMove("The SSH probe takes the resolved probe settings as input."),
    ),
    MoveSpec(
        "Linux target eligibility", 11,
        "scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_linux_only_work_keeps_linux_capacity_without_a_mac",
        "scripts/build_targets/build_targets.py",
        CannotMove("The unreachable exit needs the SSH result."),
    ),
    MoveSpec(
        "Linux target eligibility", 12,
        "scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_unreachable_host_is_excluded_without_shell_evaluation",
        "scripts/build_targets/build_targets.py",
        CannotMove("The eligibility result ends this path."),
    ),
    MoveSpec(
        "macOS target eligibility", 1,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_mac_eligibility_uses_its_first_capacity_answer_during_recovery",
        "scripts/build_targets/build_targets.py",
        CannotMove("The recovery start needs the capacity answer from free_now."),
    ),
    MoveSpec(
        "macOS target eligibility", 2,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_mac_eligibility_uses_its_first_capacity_answer_during_recovery",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "        if new_step and not recover_mac_backoff and not isinstance(selection, Pinned) and answer == \"bad\":\n" +
            "            start_probe_recovery(target, repo_root, package, kind)\n" +
            "        if target.platform == \"macos\":\n" +
            "            return mac_target_eligibility(target, repo_root, package, kind, routing, answer=answer,\n" +
            "                                          configuration=configuration, session=session, mac_scope=mac_scope,\n" +
            "                                          recover_mac_backoff=recover_mac_backoff,\n" +
            "                                          request_disk_recovery=request_disk_recovery)\n" +
            "        return ExcludedTarget(target, cast(LocalRequired, routing).reason)\n",
            "        if target.platform == \"macos\":\n" +
            "            answer_for_target = mac_target_eligibility(target, repo_root, package, kind, routing, answer=answer,\n" +
            "                                           configuration=configuration, session=session, mac_scope=mac_scope,\n" +
            "                                           recover_mac_backoff=recover_mac_backoff,\n" +
            "                                           request_disk_recovery=request_disk_recovery)\n" +
            "        else:\n" +
            "            answer_for_target = ExcludedTarget(target, cast(LocalRequired, routing).reason)\n" +
            "        if new_step and not recover_mac_backoff and not isinstance(selection, Pinned) and answer == \"bad\":\n" +
            "            start_probe_recovery(target, repo_root, package, kind)\n" +
            "        return answer_for_target\n",
        ),
    ),
    MoveSpec(
        "macOS target eligibility", 5,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_kind_table_keeps_target_order_settings_and_each_mac_decision",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "        repository = step_policy(target, repo_root, package, kind, backoff=backoff, configuration=configuration)\n" +
            "        if isinstance(repository, ExcludedTarget):\n" +
            "            return repository\n" +
            "        # An excluded step reads no probe settings.\n" +
            "        config = (eligibility.probe_settings(configuration) if isinstance(configuration, conf.ConfigRead)\n" +
            "                  else eligibility.read_config(target.settings) if isinstance(target, SshTarget) else eligibility.read_config())\n",
            "        # An excluded step reads no probe settings.\n" +
            "        config = (eligibility.probe_settings(configuration) if isinstance(configuration, conf.ConfigRead)\n" +
            "                  else eligibility.read_config(target.settings) if isinstance(target, SshTarget) else eligibility.read_config())\n" +
            "        repository = step_policy(target, repo_root, package, kind, backoff=backoff, configuration=configuration)\n" +
            "        if isinstance(repository, ExcludedTarget):\n" +
            "            return repository\n",
        ),
    ),
    MoveSpec(
        "macOS target eligibility", 6,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_unresolved_probe_excludes_target_as_busy",
        "scripts/build_targets/build_targets.py",
        CannotMove("The fallback capacity read uses the settings path from this configuration."),
    ),
    MoveSpec(
        "macOS target eligibility", 7,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_unresolved_probe_excludes_target_as_busy",
        "scripts/build_targets/build_targets.py",
        CannotMove("The blocked and backoff exits use the capacity answer."),
    ),
    MoveSpec(
        "macOS target eligibility", 9,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_explicit_session_keeps_the_block_exemption_out_of_the_environment",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "    if answer in (\"blocked\", \"backoff\"):\n" +
            "        return ExcludedTarget(target, answer)\n" +
            "    if answer == \"bad\" and not recover_mac_backoff:\n" +
            "        if request_disk_recovery is not None:\n" +
            "            recovery = request_disk_recovery(config.host, MacDiskRecoveryQuery())\n" +
            "            if isinstance(recovery, MacDiskRecoveryActive):\n" +
            "                return MacDiskRecoveryPending(target, \"disk\", recovery.disk)\n" +
            "        return EligibleTarget(target)\n",
            "    if answer == \"bad\" and not recover_mac_backoff:\n" +
            "        if request_disk_recovery is not None:\n" +
            "            recovery = request_disk_recovery(config.host, MacDiskRecoveryQuery())\n" +
            "            if isinstance(recovery, MacDiskRecoveryActive):\n" +
            "                return MacDiskRecoveryPending(target, \"disk\", recovery.disk)\n" +
            "        return EligibleTarget(target)\n" +
            "    if answer in (\"blocked\", \"backoff\"):\n" +
            "        return ExcludedTarget(target, answer)\n",
        ),
    ),
    MoveSpec(
        "macOS target eligibility", 11,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_mac_eligibility_uses_its_first_capacity_answer_during_recovery",
        "scripts/build_targets/build_targets.py",
        CannotMove("The later probe serves the opposite branch. An unconditional probe could contact the configured Mac in this test."),
    ),
    MoveSpec(
        "macOS target eligibility", 13,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_unresolved_probe_excludes_target_as_busy",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "        if isinstance(probe, offload.UnresolvedSlotStartup):\n" +
            "            return ExcludedTarget(target, \"busy\")\n" +
            "        if isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff):\n" +
            "            return ExcludedTarget(target, \"backoff\")\n",
            "        backoff_error: Exception | None = None\n" +
            "        try:\n" +
            "            backoff_active = isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff)\n" +
            "        except (OSError, ValueError) as error:\n" +
            "            backoff_error = error\n" +
            "        if isinstance(probe, offload.UnresolvedSlotStartup):\n" +
            "            return ExcludedTarget(target, \"busy\")\n" +
            "        if backoff_error is not None:\n" +
            "            raise backoff_error\n" +
            "        if backoff_active:\n" +
            "            return ExcludedTarget(target, \"backoff\")\n",
        ),
    ),
    MoveSpec(
        "macOS target eligibility", 15,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_two_mac_eligibility_reads_share_the_failure_backoff",
        "scripts/build_targets/build_targets.py",
        CannotMove("The backoff write needs the delay from this read."),
    ),
    MoveSpec(
        "macOS target eligibility", 16,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_two_mac_eligibility_reads_share_the_failure_backoff",
        "scripts/build_targets/build_targets.py",
        CannotMove("The failure exit ends this branch. Disk recovery needs a successful probe."),
    ),
    MoveSpec(
        "macOS target eligibility", 19,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_floor_sweep_admits_the_mac_after_a_disk_exclusion",
        "scripts/build_targets/build_targets.py",
        CannotMove("The disk exclusion needs the result of the sweep."),
    ),
    MoveSpec(
        "macOS target eligibility", 20,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_floor_sweep_failure_keeps_the_disk_route_and_names_the_cause",
        "scripts/build_targets/build_targets.py",
        CannotMove("This return ends the failed-sweep branch. The next row handles exceptions or a successful sweep."),
    ),
    MoveSpec(
        "Shared SSH step policy", 1,
        "scripts.build_targets.test_build_targets.RecordedStepKindTests.test_step_policy_passes_the_snapshot_backoff_to_each_remote_kind",
        "scripts/build_targets/build_targets.py",
        CannotMove("The per-verb policy reads the selected settings."),
    ),
    MoveSpec(
        "Shared SSH step policy", 2,
        "scripts.build_targets.test_build_targets.RecordedStepKindTests.test_step_policy_passes_the_snapshot_backoff_to_each_remote_kind",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "    first, *rest = eligibility.remote_step_kinds(kind)\n" +
            "    repository = eligibility.mac_step_eligibility(config, repo_root, package,\n" +
            "        remote_verb(cast(StepKind, first)), name, kind=first, backoff=backoff)\n",
            "    if not config.value(\"offload\", conf.on_off):\n" +
            "        return ExcludedTarget(target, \"off\")\n" +
            "    first, *rest = eligibility.remote_step_kinds(kind)\n" +
            "    repository = eligibility.mac_step_eligibility(config, repo_root, package,\n" +
            "        remote_verb(cast(StepKind, first)), name, kind=first, backoff=backoff, offload_checked=True)\n",
        ),
        extra_edits=(
            ("scripts/mac_test/eligibility.py", Replacement(
                "                         | claim_state.ResolveMacRepository = claim_state.RESOLVE_MAC_REPOSITORY\n" +
                "                         ) -> KnownRepository | IneligibleMacStep:\n" +
                "    \"\"\"Share repository, package/workspace and backoff rules with eligible --kind.\"\"\"\n" +
                "    enabled = config.enabled if isinstance(config, OffloadConfig) else config.value(\"offload\", conf.on_off)\n",
                "                         | claim_state.ResolveMacRepository = claim_state.RESOLVE_MAC_REPOSITORY,\n" +
                "                         offload_checked: bool = False\n" +
                "                         ) -> KnownRepository | IneligibleMacStep:\n" +
                "    \"\"\"Share repository, package/workspace and backoff rules with eligible --kind.\"\"\"\n" +
                "    enabled = offload_checked or (config.enabled if isinstance(config, OffloadConfig) else config.value(\"offload\", conf.on_off))\n",
            )),
        ),
    ),
    MoveSpec(
        "Shared SSH step policy", 3,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_kind_table_keeps_target_order_settings_and_each_mac_decision",
        "scripts/mac_test/eligibility.py",
        Replacement(
            "    if not enabled:\n" +
            "        return IneligibleMacStep(\"off\")\n" +
            "    platform = configured_ssh_target(target).platform if target else \"macos\"\n",
            "    platform = configured_ssh_target(target).platform if target else \"macos\"\n" +
            "    if not enabled:\n" +
            "        return IneligibleMacStep(\"off\")\n",
        ),
    ),
    MoveSpec(
        "Shared SSH step policy", 4,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_kind_table_keeps_target_order_settings_and_each_mac_decision",
        "scripts/mac_test/eligibility.py",
        CannotMove("The platform branch selects the appropriate repository identity read."),
    ),
    MoveSpec(
        "Shared SSH step policy", 5,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_copy_folder_names_keep_the_repository_linux_only_policy",
        "scripts/mac_test/eligibility.py",
        CannotMove("The Linux identity read belongs to the other platform branch."),
    ),
    MoveSpec(
        "Shared SSH step policy", 6,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_kind_table_keeps_target_order_settings_and_each_mac_decision",
        "scripts/mac_test/eligibility.py",
        CannotMove("The linux_only lookup belongs to the macOS branch."),
    ),
    MoveSpec(
        "Shared SSH step policy", 7,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_copy_folder_names_keep_the_repository_linux_only_policy",
        "scripts/mac_test/eligibility.py",
        CannotMove("The manifest or named-package lookup uses the linux_only list."),
    ),
    MoveSpec(
        "Shared SSH step policy", 8,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_copy_folder_names_keep_the_repository_linux_only_policy",
        "scripts/mac_test/eligibility.py",
        CannotMove("The dependency scan takes the workspace member paths from this read."),
    ),
    MoveSpec(
        "Shared SSH step policy", 10,
        "scripts.build_targets.test_targets.EligibilityTests.test_mac_table_uses_the_offload_linux_only_rule",
        "scripts/mac_test/eligibility.py",
        Replacement(
            "    policy = configured_step_policy(config, platform, repository, repo_root, package, kind or verb_kind(verb))\n" +
            "    if isinstance(policy, IneligibleMacStep):\n" +
            "        return policy\n" +
            "    return backoff_eligibility(policy, target, backoff)\n",
            "    policy = configured_step_policy(config, platform, repository, repo_root, package, kind or verb_kind(verb))\n" +
            "    timer = read_backoff(time.time(), target) if isinstance(backoff, ReadBackoff) else backoff\n" +
            "    if isinstance(policy, IneligibleMacStep):\n" +
            "        return policy\n" +
            "    return backoff_eligibility(policy, target, timer)\n",
        ),
    ),
    MoveSpec(
        "Shared SSH step policy", 11,
        "scripts.mac_test.test_offload.BackoffReadTests.test_a_passed_backoff_decides_eligibility_without_a_read",
        "scripts/mac_test/eligibility.py",
        CannotMove("The backoff decision ends the function."),
    ),
    MoveSpec(
        "offload.probe_reachability", 1,
        "scripts.mac_test.test_offload.OffloadSettingsTests.test_reachability_probe_runs_only_a_read_only_remote_command",
        "scripts/mac_test/offload.py",
        CannotMove("The reachability result uses the SSH exit status."),
    ),
    MoveSpec(
        "offload.probe_reachability", 2,
        "scripts.mac_test.test_offload.OffloadSettingsTests.test_failed_reachability_command_reports_unreachable",
        "scripts/mac_test/offload.py",
        CannotMove("This return ends the probe. There is no later machine step."),
    ),
    MoveSpec(
        "offload.probe_mac", 3,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_recovery_copies_an_absent_mirror_before_the_real_linux_shell_probe",
        "scripts/mac_test/offload.py",
        Replacement(
            "        from scripts.mac_test import linux_runner\n" +
            "        script = linux_runner.probe_command_script(remote_mirror(repository, target, slot), runner_values(config, target),\n" +
            "                                                   repository.policy_name)\n" +
            "        if isinstance(probe_reachability(controller, config), UnreachableHost):\n" +
            "            return _record_probe_failure(target, \"SSH reachability check failed\")\n",
            "        if isinstance(probe_reachability(controller, config), UnreachableHost):\n" +
            "            return _record_probe_failure(target, \"SSH reachability check failed\")\n" +
            "        from scripts.mac_test import linux_runner\n" +
            "        script = linux_runner.probe_command_script(remote_mirror(repository, target, slot), runner_values(config, target),\n" +
            "                                                   repository.policy_name)\n",
        ),
    ),
    MoveSpec(
        "offload.probe_mac", 4,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_recovery_copies_an_absent_mirror_before_the_real_linux_shell_probe",
        "scripts/mac_test/offload.py",
        Replacement(
            "        if isinstance(probe_reachability(controller, config), UnreachableHost):\n" +
            "            return _record_probe_failure(target, \"SSH reachability check failed\")\n" +
            "        timeout_s = linux_runner.positive_setting(config.values, \"shell_timeout_s\") + config.probe_timeout_s\n" +
            "    else:\n" +
            "        script = probe_script(repository, target, slot)\n" +
            "        timeout_s = config.probe_timeout_s\n" +
            "    identity = controller.claim_identity\n" +
            "    watch_root = offload_mirror_root.get() if not linux else None\n" +
            "    if isinstance(identity, claim_state.ClaimIdentity):\n" +
            "        path = pending_start_path(target, identity, scope_key=controller.claim_scope_key)\n" +
            "        path.parent.mkdir(parents=True, exist_ok=True)\n" +
            "        write_text_atomic(path, pending_start_key(identity))\n" +
            "        prepare = prepare_start_fence_command(identity, target, scope_key=controller.claim_scope_key,\n" +
            "                                              machine_id_timeout=timeout_s if watch_root is not None else None)\n" +
            "        script = (\"(\\n\" + script + \"\\n)\\nprobe_status=$?\\n\"\n" +
            "                  + \"if [ \\\"$probe_status\\\" -eq 0 ]; then\\n\"\n" +
            "                  + prepare + \" || exit 1\\nfi\\n\"\n" +
            "                  + 'exit \"$probe_status\"')\n",
            "        timeout_s = linux_runner.positive_setting(config.values, \"shell_timeout_s\") + config.probe_timeout_s\n" +
            "    else:\n" +
            "        script = probe_script(repository, target, slot)\n" +
            "        timeout_s = config.probe_timeout_s\n" +
            "    identity = controller.claim_identity\n" +
            "    watch_root = offload_mirror_root.get() if not linux else None\n" +
            "    if isinstance(identity, claim_state.ClaimIdentity):\n" +
            "        path = pending_start_path(target, identity, scope_key=controller.claim_scope_key)\n" +
            "        path.parent.mkdir(parents=True, exist_ok=True)\n" +
            "        write_text_atomic(path, pending_start_key(identity))\n" +
            "        prepare = prepare_start_fence_command(identity, target, scope_key=controller.claim_scope_key,\n" +
            "                                              machine_id_timeout=timeout_s if watch_root is not None else None)\n" +
            "        script = (\"(\\n\" + script + \"\\n)\\nprobe_status=$?\\n\"\n" +
            "                  + \"if [ \\\"$probe_status\\\" -eq 0 ]; then\\n\"\n" +
            "                  + prepare + \" || exit 1\\nfi\\n\"\n" +
            "                  + 'exit \"$probe_status\"')\n" +
            "    if linux and isinstance(config, OffloadConfig) and isinstance(probe_reachability(controller, config), UnreachableHost):\n" +
            "        return _record_probe_failure(target, \"SSH reachability check failed\")\n",
        ),
    ),
    MoveSpec(
        "offload.probe_mac", 9,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_probe_logs_only_failure_and_recovery_transitions",
        "scripts/mac_test/offload.py",
        CannotMove("The watch update needs a successful, parsed SSH result."),
    ),
    MoveSpec(
        "offload.probe_mac", 13,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_probe_logs_only_failure_and_recovery_transitions",
        "scripts/mac_test/offload.py",
        CannotMove("Linux parity belongs to the Linux branch. The Mac probe lacks its settings and parity data."),
    ),
    MoveSpec(
        "offload.probe_mac", 14,
        "scripts.mac_test.test_offload.OffloadSettingsTests.test_sender_normalizes_multiline_tool_versions_before_parity",
        "scripts/mac_test/offload.py",
        CannotMove("The parity test needs the expected tools and scripts from this read."),
    ),
    MoveSpec(
        "offload.probe_mac", 15,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_recovery_copies_an_absent_mirror_before_the_real_linux_shell_probe",
        "scripts/mac_test/offload.py",
        Replacement(
            "            if not isinstance(expected, UnavailableToolParity) and all(values.get(key) == expected[key] for key in (\"nextest\", \"mend\", \"scripts_commit\")):\n" +
            "                return succeeded(probe)\n" +
            "            from scripts.mac_test import linux_runner\n" +
            "            detail = (linux_runner.version_mismatch(target, values,\n" +
            "                      {\"nextest\": expected[\"nextest\"], \"mend\": expected[\"mend\"]},\n" +
            "                      config.values.get(\"version_pin_file\", \"\"))\n" +
            "                      if not isinstance(expected, UnavailableToolParity) else \"\")\n" +
            "            if detail:\n",
            "            from scripts.mac_test import linux_runner\n" +
            "            detail = (linux_runner.version_mismatch(target, values,\n" +
            "                      {\"nextest\": expected[\"nextest\"], \"mend\": expected[\"mend\"]},\n" +
            "                      config.values.get(\"version_pin_file\", \"\"))\n" +
            "                      if not isinstance(expected, UnavailableToolParity) else \"\")\n" +
            "            if not isinstance(expected, UnavailableToolParity) and all(values.get(key) == expected[key] for key in (\"nextest\", \"mend\", \"scripts_commit\")):\n" +
            "                return succeeded(probe)\n" +
            "            if detail:\n",
        ),
    ),
    MoveSpec(
        "offload.probe_mac", 16,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_recovery_preserves_the_repository_decline_when_tools_still_differ",
        "scripts/mac_test/offload.py",
        CannotMove("The mismatch output needs the detail from this computation."),
    ),
    MoveSpec(
        "offload.probe_mac", 17,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_version_decline_stays_repository_specific_after_backoff_expires",
        "scripts/mac_test/offload.py",
        CannotMove("The fallback failure write belongs to the branch without mismatch detail."),
    ),
    MoveSpec(
        "offload.probe_mac", 18,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_probe_logs_only_failure_and_recovery_transitions",
        "scripts/mac_test/offload.py",
        CannotMove("The failure helper returns the final result. There is no later machine step."),
    ),
    MoveSpec(
        "offload.probe_mac_host", 1,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_mac_cycle_applies_each_mirrors_setup_result",
        "scripts/mac_test/offload.py",
        Replacement(
            "    script: list[str] = []\n" +
            "    if setup_mirrors:\n" +
            "        root = mac_mirror_root()\n" +
            "        for index, mirror in enumerate(setup_mirrors):\n" +
            "            setup = copies.mirror_probe_setup(f\"{root.relative}/{mirror}\")\n" +
            "            script.extend((f\"if ( {setup} ); then\", f\"printf 'mirror_setup={index}\\\\tready\\\\n'\",\n" +
            "                           \"else\", f\"printf 'mirror_setup={index}\\\\tfailed\\\\n'\", \"fi\"))\n" +
            "    script.append(_MAC_DISK_PROBE)\n" +
            "    if mirrors:\n" +
            "        script.append('if mac_cwd_records=$(lsof -a -u \"$(id -u)\" -d cwd -Fpn); then')\n" +
            "        script.append('lsof() { printf \"%s\\\\n\" \"$mac_cwd_records\"; }')\n" +
            "        for index, mirror in enumerate(mirrors):\n" +
            "            selector = mirror_selector_script(KnownRepository(mirror), target)\n" +
            "            script.extend((\"(\", selector, 'for pid in $(select_leftovers); do',\n" +
            "                'start=$(ps -p \"$pid\" -o lstart=) || continue',\n" +
            "                f\"\"\"printf 'mirror_process={index}\\\\t%s\\\\t%s\\\\n' \"$pid\" \"$start\" \"\"\",\n" +
            "                \"done\", \")\"))\n" +
            "        script.append(\"fi\")\n",
            "    script: list[str] = []\n" +
            "    if mirrors:\n" +
            "        script.append('if mac_cwd_records=$(lsof -a -u \"$(id -u)\" -d cwd -Fpn); then')\n" +
            "        script.append('lsof() { printf \"%s\\\\n\" \"$mac_cwd_records\"; }')\n" +
            "        for index, mirror in enumerate(mirrors):\n" +
            "            selector = mirror_selector_script(KnownRepository(mirror), target)\n" +
            "            script.extend((\"(\", selector, 'for pid in $(select_leftovers); do',\n" +
            "                'start=$(ps -p \"$pid\" -o lstart=) || continue',\n" +
            "                f\"\"\"printf 'mirror_process={index}\\\\t%s\\\\t%s\\\\n' \"$pid\" \"$start\" \"\"\",\n" +
            "                \"done\", \")\"))\n" +
            "        script.append(\"fi\")\n" +
            "    if setup_mirrors:\n" +
            "        root = mac_mirror_root()\n" +
            "        for index, mirror in enumerate(setup_mirrors):\n" +
            "            setup = copies.mirror_probe_setup(f\"{root.relative}/{mirror}\")\n" +
            "            script.extend((f\"if ( {setup} ); then\", f\"printf 'mirror_setup={index}\\\\tready\\\\n'\",\n" +
            "                           \"else\", f\"printf 'mirror_setup={index}\\\\tfailed\\\\n'\", \"fi\"))\n" +
            "    script.append(_MAC_DISK_PROBE)\n",
        ),
    ),
    MoveSpec(
        "offload.probe_mac_host", 2,
        "scripts.mac_test.test_floor_sweep.FloorSweepTests.test_host_probe_reads_disk_and_saved_mirror_processes_in_one_command",
        "scripts/mac_test/offload.py",
        CannotMove("The SSH capture takes the script that contains the process scan."),
    ),
    MoveSpec(
        "offload.probe_mac_host", 3,
        "scripts.mac_test.test_floor_sweep.FloorSweepTests.test_host_probe_reads_disk_and_saved_mirror_processes_in_one_command",
        "scripts/mac_test/offload.py",
        CannotMove("The success record needs a successful, parsed result."),
    ),
    MoveSpec(
        "offload.probe_mac_host", 4,
        "scripts.mac_test.test_floor_sweep.FloorSweepTests.test_host_probe_reads_disk_and_saved_mirror_processes_in_one_command",
        "scripts/mac_test/offload.py",
        Replacement(
            "            record_reachable(target, probe_started_ns=started_ns)\n" +
            "            processes: dict[str, MacMirrorProcess] = {}\n" +
            "            setups = dict.fromkeys(setup_mirrors, MacMirrorSetup.UNREPORTED)\n" +
            "            for line in result.stdout.splitlines():\n" +
            "                label, _, payload = line.partition(\"=\")\n" +
            "                if label not in (\"mirror_setup\", \"mirror_process\"):\n" +
            "                    continue\n" +
            "                index_text, tab, payload = payload.partition(\"\\t\")\n" +
            "                if not (tab and index_text.isascii() and index_text.isdecimal()):\n" +
            "                    continue\n" +
            "                index = int(index_text)\n" +
            "                if label == \"mirror_setup\":\n" +
            "                    if index < len(setup_mirrors) and payload in (\"ready\", \"failed\"):\n" +
            "                        setups[setup_mirrors[index]] = MacMirrorSetup(payload)\n" +
            "                elif index < len(mirrors):\n" +
            "                    pid_text, _, start_time = payload.partition(\"\\t\")\n" +
            "                    if pid_text.isascii() and pid_text.isdecimal() and int(pid_text) > 0 and start_time.strip():\n" +
            "                        _ = processes.setdefault(mirrors[index], MacMirrorProcess(int(pid_text), start_time.strip()))\n" +
            "            return MacHostProbeSnapshot(disk, processes, setups)\n",
            "            processes: dict[str, MacMirrorProcess] = {}\n" +
            "            setups = dict.fromkeys(setup_mirrors, MacMirrorSetup.UNREPORTED)\n" +
            "            for line in result.stdout.splitlines():\n" +
            "                label, _, payload = line.partition(\"=\")\n" +
            "                if label not in (\"mirror_setup\", \"mirror_process\"):\n" +
            "                    continue\n" +
            "                index_text, tab, payload = payload.partition(\"\\t\")\n" +
            "                if not (tab and index_text.isascii() and index_text.isdecimal()):\n" +
            "                    continue\n" +
            "                index = int(index_text)\n" +
            "                if label == \"mirror_setup\":\n" +
            "                    if index < len(setup_mirrors) and payload in (\"ready\", \"failed\"):\n" +
            "                        setups[setup_mirrors[index]] = MacMirrorSetup(payload)\n" +
            "                elif index < len(mirrors):\n" +
            "                    pid_text, _, start_time = payload.partition(\"\\t\")\n" +
            "                    if pid_text.isascii() and pid_text.isdecimal() and int(pid_text) > 0 and start_time.strip():\n" +
            "                        _ = processes.setdefault(mirrors[index], MacMirrorProcess(int(pid_text), start_time.strip()))\n" +
            "            record_reachable(target, probe_started_ns=started_ns)\n" +
            "            return MacHostProbeSnapshot(disk, processes, setups)\n",
        ),
    ),
    MoveSpec(
        "offload.probe_mac_host", 5,
        "scripts.mac_test.test_floor_sweep.FloorSweepTests.test_host_probe_reads_disk_and_saved_mirror_processes_in_one_command",
        "scripts/mac_test/offload.py",
        CannotMove("Both outcomes return the final result. There is no later machine step."),
    ),
    MoveSpec(
        "Probe result and backoff helpers", 1,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_good_mac_probe_ends_active_backoff",
        "scripts/mac_test/offload.py",
        CannotMove("The result lock uses the resolved backoff directory."),
    ),
    MoveSpec(
        "Probe result and backoff helpers", 2,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_mac_recovery_returns_when_the_probe_result_lock_is_busy",
        "scripts/mac_test/offload.py",
        Replacement(
            "    try:\n" +
            "        with claim_state.locked(mark.parent / PROBE_RESULT_LOCK_NAME, wait=False):\n" +
            "            for path in (mark, backoff):\n" +
            "                try:\n" +
            "                    if path.stat().st_mtime_ns >= probe_started_ns:\n" +
            "                        return\n" +
            "                except FileNotFoundError:\n" +
            "                    continue\n" +
            "            changed = mark.exists()\n" +
            "            mark.unlink(missing_ok=True)\n" +
            "            backoff.unlink(missing_ok=True)\n",
            "    try:\n" +
            "        newer_mark = False\n" +
            "        for path in (mark, backoff):\n" +
            "            try:\n" +
            "                if path.stat().st_mtime_ns >= probe_started_ns:\n" +
            "                    newer_mark = True\n" +
            "                    break\n" +
            "            except FileNotFoundError:\n" +
            "                continue\n" +
            "        with claim_state.locked(mark.parent / PROBE_RESULT_LOCK_NAME, wait=False):\n" +
            "            if newer_mark:\n" +
            "                return\n" +
            "            changed = mark.exists()\n" +
            "            mark.unlink(missing_ok=True)\n" +
            "            backoff.unlink(missing_ok=True)\n",
        ),
    ),
    MoveSpec(
        "Probe result and backoff helpers", 3,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_good_mac_probe_preserves_a_backoff_written_during_the_probe",
        "scripts/mac_test/offload.py",
        Replacement(
            "            for path in (mark, backoff):\n" +
            "                try:\n" +
            "                    if path.stat().st_mtime_ns >= probe_started_ns:\n" +
            "                        return\n" +
            "                except FileNotFoundError:\n" +
            "                    continue\n" +
            "            changed = mark.exists()\n" +
            "            mark.unlink(missing_ok=True)\n" +
            "            backoff.unlink(missing_ok=True)\n",
            "            changed = mark.exists()\n" +
            "            for path in (mark, backoff):\n" +
            "                try:\n" +
            "                    if path.stat().st_mtime_ns >= probe_started_ns:\n" +
            "                        return\n" +
            "                except FileNotFoundError:\n" +
            "                    continue\n" +
            "            mark.unlink(missing_ok=True)\n" +
            "            backoff.unlink(missing_ok=True)\n",
        ),
    ),
    MoveSpec(
        "Probe result and backoff helpers", 4,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_probe_logs_only_failure_and_recovery_transitions",
        "scripts/mac_test/offload.py",
        CannotMove("The success record ends this helper. The failure path belongs to a different entry."),
    ),
    MoveSpec(
        "Probe result and backoff helpers", 7,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_probe_logs_only_failure_and_recovery_transitions",
        "scripts/mac_test/offload.py",
        CannotMove("The failure record ends this helper. The backoff write belongs to a different entry."),
    ),
    MoveSpec(
        "Probe result and backoff helpers", 8,
        "scripts.mac_test.test_target_state.TargetStateTests.test_backoff_writes_and_expiry_are_independent",
        "scripts/mac_test/offload.py",
        CannotMove("The lock uses the resolved backoff directory."),
    ),
    MoveSpec(
        "Probe result and backoff helpers", 10,
        "scripts.mac_test.test_target_state.TargetStateTests.test_backoff_writes_and_expiry_are_independent",
        "scripts/mac_test/offload.py",
        CannotMove("The atomic write ends the helper. There is no later machine step."),
    ),
    MoveSpec(
        "Mac disk sweep", 1,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_floor_sweep_admits_the_mac_after_a_disk_exclusion",
        "scripts/mac_test/offload.py",
        CannotMove("The ready exit needs the floor and the comparison."),
    ),
    MoveSpec(
        "Mac disk sweep", 4,
        "scripts.mac_test.test_floor_sweep.FloorSweepTests.test_two_callers_share_one_sweep_and_both_read_after_it",
        "scripts/mac_test/offload.py",
        Replacement(
            "            try:\n" +
            "                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n" +
            "            except BlockingIOError:\n" +
            "                fcntl.flock(lock, fcntl.LOCK_EX)\n" +
            "            else:\n" +
            "                _ = lock.seek(0)\n" +
            "                _ = lock.truncate()\n" +
            "                _ = lock.write(\"floor sweep was interrupted\")\n" +
            "                lock.flush()\n" +
            "                if isinstance(config, OffloadConfig):\n" +
            "                    settings = eligibility.config_path() if isinstance(config.source, DefaultMacSettings) else config.source\n" +
            "                    timeout = conf.read(settings).number(\"floor_sweep_timeout_s\")\n" +
            "                else:\n" +
            "                    timeout = config.configuration.number(\"floor_sweep_timeout_s\")\n",
            "            _ = lock.seek(0)\n" +
            "            _ = lock.truncate()\n" +
            "            _ = lock.write(\"floor sweep was interrupted\")\n" +
            "            lock.flush()\n" +
            "            try:\n" +
            "                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n" +
            "            except BlockingIOError:\n" +
            "                fcntl.flock(lock, fcntl.LOCK_EX)\n" +
            "            else:\n" +
            "                if isinstance(config, OffloadConfig):\n" +
            "                    settings = eligibility.config_path() if isinstance(config.source, DefaultMacSettings) else config.source\n" +
            "                    timeout = conf.read(settings).number(\"floor_sweep_timeout_s\")\n" +
            "                else:\n" +
            "                    timeout = config.configuration.number(\"floor_sweep_timeout_s\")\n",
        ),
    ),
    MoveSpec(
        "Mac disk sweep", 6,
        "scripts.mac_test.test_floor_sweep.FloorSweepTests.test_sweep_uses_live_timeout_and_holds_no_claim_lock",
        "scripts/mac_test/offload.py",
        CannotMove("The sweep command uses the timeout from this read."),
    ),
    MoveSpec(
        "Mac disk sweep", 7,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_floor_sweep_failure_keeps_the_disk_route_and_names_the_cause",
        "scripts/mac_test/offload.py",
        CannotMove("The result marker uses the outcome of the sweep command."),
    ),
    MoveSpec(
        "Mac disk sweep", 9,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_floor_sweep_admits_the_mac_after_a_disk_exclusion",
        "scripts/mac_test/offload.py",
        CannotMove("The disk decision needs the saved result and the new probe."),
    ),
    MoveSpec(
        "Mac disk sweep", 10,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_floor_sweep_shortfall_keeps_the_disk_route",
        "scripts/mac_test/offload.py",
        CannotMove("All sweep outcomes return here. There is no later machine step."),
    ),
    MoveSpec(
        "Probe recovery start and worker", 1,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_new_step_copies_the_tree_and_deduplicates_the_probe",
        "scripts/build_targets/build_targets.py",
        CannotMove("The lock file creation needs the resolved state directory."),
    ),
    MoveSpec(
        "Probe recovery start and worker", 2,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_new_step_copies_the_tree_and_deduplicates_the_probe",
        "scripts/build_targets/build_targets.py",
        CannotMove("The recovery flock needs the open descriptor."),
    ),
    MoveSpec(
        "Probe recovery start and worker", 3,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_new_step_copies_the_tree_and_deduplicates_the_probe",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "        try:\n" +
            "            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n" +
            "        except BlockingIOError:\n" +
            "            return\n" +
            "        arguments = [str(Path(__file__).parents[1] / \"lib/py\"), str(Path(__file__)), \"recover-probe\",\n" +
            "                     \"--target\", target.name, \"--repo-root\", str(repo_root), \"--package\", package,\n" +
            "                     \"--kind\", kind, \"--recovery-fd\", str(lock.fileno())]\n" +
            "        os.set_inheritable(lock.fileno(), True)\n" +
            "        try:\n" +
            "            with open(os.devnull, \"r+\") as output:\n" +
            "                pid = os.posix_spawn(arguments[0], arguments, dict(os.environ), setsid=True,\n" +
            "                    file_actions=tuple((os.POSIX_SPAWN_DUP2, output.fileno(), fd) for fd in (0, 1, 2)))\n" +
            "        finally:\n" +
            "            os.set_inheritable(lock.fileno(), False)\n" +
            "        threading.Thread(target=os.waitpid, args=(pid, 0), name=\"probe-recovery-reaper\", daemon=True).start()\n",
            "        arguments = [str(Path(__file__).parents[1] / \"lib/py\"), str(Path(__file__)), \"recover-probe\",\n" +
            "                     \"--target\", target.name, \"--repo-root\", str(repo_root), \"--package\", package,\n" +
            "                     \"--kind\", kind, \"--recovery-fd\", str(lock.fileno())]\n" +
            "        os.set_inheritable(lock.fileno(), True)\n" +
            "        try:\n" +
            "            with open(os.devnull, \"r+\") as output:\n" +
            "                try:\n" +
            "                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n" +
            "                except BlockingIOError:\n" +
            "                    return\n" +
            "                pid = os.posix_spawn(arguments[0], arguments, dict(os.environ), setsid=True,\n" +
            "                    file_actions=tuple((os.POSIX_SPAWN_DUP2, output.fileno(), fd) for fd in (0, 1, 2)))\n" +
            "        finally:\n" +
            "            os.set_inheritable(lock.fileno(), False)\n" +
            "        threading.Thread(target=os.waitpid, args=(pid, 0), name=\"probe-recovery-reaper\", daemon=True).start()\n",
        ),
    ),
    MoveSpec(
        "Probe recovery start and worker", 4,
        "scripts.build_targets.test_build_targets.FolderInvocationTests.test_recovery_probe_children_are_reaped_after_exit",
        "scripts/build_targets/build_targets.py",
        CannotMove("The worker uses the descriptor passed at spawn. Its lifetime cannot start before the spawn."),
    ),
    MoveSpec(
        "Probe recovery start and worker", 5,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_new_step_copies_the_tree_and_deduplicates_the_probe",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "    with os.fdopen(args.recovery_fd):\n" +
            "        target = target_config.configured_ssh_target(args.target)\n" +
            "        config = ssh_target_config(target)\n" +
            "        if isinstance(config, ExcludedTarget):\n" +
            "            return 0\n",
            "    with os.fdopen(args.recovery_fd) as recovery_lock:\n" +
            "        fcntl.flock(recovery_lock, fcntl.LOCK_UN)\n" +
            "        target = target_config.configured_ssh_target(args.target)\n" +
            "        config = ssh_target_config(target)\n" +
            "        if isinstance(config, ExcludedTarget):\n" +
            "            return 0\n" +
            "        try:\n" +
            "            fcntl.flock(recovery_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n" +
            "        except BlockingIOError:\n" +
            "            return 0\n",
        ),
    ),
    MoveSpec(
        "Probe recovery start and worker", 8,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_new_step_copies_the_tree_and_deduplicates_the_probe",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "        paths = mac_test.state_paths(target.name)\n" +
            "        if mac_test.free_now(paths, target.settings, Path(args.repo_root), mac_repository=mac_repository) != \"bad\":\n" +
            "            return 0\n" +
            "        request = offload.OffloadRequest(\n" +
            "            Path(args.repo_root), args.package, f\"probe-{os.getpid()}\", offload.NoResultFile(), (),\n" +
            "            owner=\"verify\", holder_session=offload.holder_session(), target=target.name,\n" +
            "            verb=remote_verb(cast(StepKind, args.kind)), kind=args.kind)\n" +
            "        controller = offload.ProcessController()\n" +
            "        try:\n" +
            "            with offload.interrupt_handlers(controller):\n" +
            "                with ExitStack() as leases:\n" +
            "                    try:\n" +
            "                        leases.enter_context(copies.remote_lease(offload.request_mirror(config, request, repository)))\n" +
            "                    except copies.BusyRemoteMirror:\n" +
            "                        return 0\n",
            "        paths = mac_test.state_paths(target.name)\n" +
            "        request = offload.OffloadRequest(\n" +
            "            Path(args.repo_root), args.package, f\"probe-{os.getpid()}\", offload.NoResultFile(), (),\n" +
            "            owner=\"verify\", holder_session=offload.holder_session(), target=target.name,\n" +
            "            verb=remote_verb(cast(StepKind, args.kind)), kind=args.kind)\n" +
            "        controller = offload.ProcessController()\n" +
            "        try:\n" +
            "            with offload.interrupt_handlers(controller):\n" +
            "                with ExitStack() as leases:\n" +
            "                    try:\n" +
            "                        leases.enter_context(copies.remote_lease(offload.request_mirror(config, request, repository)))\n" +
            "                    except copies.BusyRemoteMirror:\n" +
            "                        return 0\n" +
            "                    if mac_test.free_now(paths, target.settings, Path(args.repo_root), mac_repository=mac_repository) != \"bad\":\n" +
            "                        return 0\n",
        ),
    ),
    MoveSpec(
        "Probe recovery start and worker", 9,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_new_step_copies_the_tree_and_deduplicates_the_probe",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "                    try:\n" +
            "                        leases.enter_context(copies.remote_lease(offload.request_mirror(config, request, repository)))\n" +
            "                    except copies.BusyRemoteMirror:\n" +
            "                        return 0\n" +
            "                    claim = offload.claim_for_run(controller, config, request, repository,\n" +
            "                        mac_repository=(mac_repository if isinstance(mac_repository, claim_state.MacRepositoryIdentity)\n" +
            "                                        else claim_state.NO_SAVED_MAC_REPOSITORY))\n" +
            "                    if not isinstance(claim, offload.FreshMacClaim):\n" +
            "                        return 0\n",
            "                    claim = offload.claim_for_run(controller, config, request, repository,\n" +
            "                        mac_repository=(mac_repository if isinstance(mac_repository, claim_state.MacRepositoryIdentity)\n" +
            "                                        else claim_state.NO_SAVED_MAC_REPOSITORY))\n" +
            "                    if not isinstance(claim, offload.FreshMacClaim):\n" +
            "                        return 0\n" +
            "                    try:\n" +
            "                        leases.enter_context(copies.remote_lease(offload.request_mirror(config, request, repository)))\n" +
            "                    except copies.BusyRemoteMirror:\n" +
            "                        return 0\n",
        ),
    ),
    MoveSpec(
        "Probe recovery start and worker", 10,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_new_step_copies_the_tree_and_deduplicates_the_probe",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "                    if not isinstance(claim, offload.FreshMacClaim):\n" +
            "                        return 0\n" +
            "                    try:\n" +
            "                        saved = controller.mac_repository\n",
            "                    saved = controller.mac_repository\n" +
            "                    if not isinstance(claim, offload.FreshMacClaim):\n" +
            "                        return 0\n" +
            "                    try:\n",
        ),
    ),
    MoveSpec(
        "Probe recovery start and worker", 13,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_new_step_copies_the_tree_and_deduplicates_the_probe",
        "scripts/mac_test/offload.py",
        Replacement(
            "    clean = controller.capture_copy([\"git\", \"-C\", str(root), \"diff\", \"HEAD\", \"--quiet\", \"--\", *paths])\n" +
            "    if not isinstance(clean, CommandOutput) or clean.status != 0:\n" +
            "        return False\n" +
            "    expected = expected_linux_parity(controller, config)\n" +
            "    if isinstance(expected, UnavailableToolParity):\n" +
            "        return False\n" +
            "    commit = controller.capture_copy([\"git\", \"-C\", str(root), \"rev-parse\", \"HEAD\"],\n" +
            "                                CommandTimeLimit(config.probe_timeout_s))\n" +
            "    if not isinstance(commit, CommandOutput) or commit.status != 0 or commit.stdout.strip() != expected[\"scripts_commit\"]:\n" +
            "        return False\n" +
            "    with tempfile.NamedTemporaryFile(\"w\", encoding=\"utf-8\", prefix=\"target-scripts-\") as manifest:\n" +
            "        _ = manifest.write(\"\\n\".join(paths) + \"\\n\")\n" +
            "        manifest.flush()\n" +
            "        result = controller.capture_copy([\"rsync\", copies.RSYNC_RECEIVER_WRITE_TIME_FLAGS, \"--compress\", f\"--files-from={manifest.name}\",\n" +
            "                                     \"-e\", shlex.join([\"ssh\", *ssh_options(config.connection)]),\n" +
            "                                     f\"{root}/\", f\"{config.host}:.claude/\"])\n",
            "    clean = controller.capture_copy([\"git\", \"-C\", str(root), \"diff\", \"HEAD\", \"--quiet\", \"--\", *paths])\n" +
            "    if not isinstance(clean, CommandOutput) or clean.status != 0:\n" +
            "        return False\n" +
            "    expected = expected_linux_parity(controller, config)\n" +
            "    if isinstance(expected, UnavailableToolParity):\n" +
            "        return False\n" +
            "    with tempfile.NamedTemporaryFile(\"w\", encoding=\"utf-8\", prefix=\"target-scripts-\") as manifest:\n" +
            "        _ = manifest.write(\"\\n\".join(paths) + \"\\n\")\n" +
            "        manifest.flush()\n" +
            "        result = controller.capture_copy([\"rsync\", copies.RSYNC_RECEIVER_WRITE_TIME_FLAGS, \"--compress\", f\"--files-from={manifest.name}\",\n" +
            "                                     \"-e\", shlex.join([\"ssh\", *ssh_options(config.connection)]),\n" +
            "                                     f\"{root}/\", f\"{config.host}:.claude/\"])\n" +
            "    commit = controller.capture_copy([\"git\", \"-C\", str(root), \"rev-parse\", \"HEAD\"],\n" +
            "                                CommandTimeLimit(config.probe_timeout_s))\n" +
            "    if not isinstance(commit, CommandOutput) or commit.status != 0 or commit.stdout.strip() != expected[\"scripts_commit\"]:\n" +
            "        return False\n",
        ),
    ),
    MoveSpec(
        "Probe recovery start and worker", 14,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_new_step_copies_the_tree_and_deduplicates_the_probe",
        "scripts/mac_test/offload.py",
        Replacement(
            "    if not isinstance(result, CommandOutput) or result.status != 0:\n" +
            "        return False\n" +
            "    clean = controller.capture_copy([\"git\", \"-C\", str(root), \"diff\", \"HEAD\", \"--quiet\", \"--\", *paths])\n" +
            "    current_commit = controller.capture_copy([\"git\", \"-C\", str(root), \"rev-parse\", \"HEAD\"],\n" +
            "                                       CommandTimeLimit(config.probe_timeout_s))\n" +
            "    if (not isinstance(clean, CommandOutput) or clean.status != 0\n" +
            "            or not isinstance(current_commit, CommandOutput) or current_commit.status != 0\n" +
            "            or current_commit.stdout != commit.stdout):\n" +
            "        return False\n",
            "    clean = controller.capture_copy([\"git\", \"-C\", str(root), \"diff\", \"HEAD\", \"--quiet\", \"--\", *paths])\n" +
            "    current_commit = controller.capture_copy([\"git\", \"-C\", str(root), \"rev-parse\", \"HEAD\"],\n" +
            "                                       CommandTimeLimit(config.probe_timeout_s))\n" +
            "    if (not isinstance(clean, CommandOutput) or clean.status != 0\n" +
            "            or not isinstance(current_commit, CommandOutput) or current_commit.status != 0\n" +
            "            or current_commit.stdout != commit.stdout):\n" +
            "        return False\n" +
            "    if not isinstance(result, CommandOutput) or result.status != 0:\n" +
            "        return False\n",
        ),
    ),
    MoveSpec(
        "Probe recovery start and worker", 16,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_recovery_copies_an_absent_mirror_before_the_real_linux_shell_probe",
        "scripts/mac_test/offload.py",
        Replacement(
            "def copy_tracked_scripts(controller: ProcessController, config: OffloadConfig) -> bool:\n",
            "def copy_tracked_scripts(controller: ProcessController, config: OffloadConfig, *,\n" +
            "                         before_stamp: Callable[[], bool] = lambda: True) -> bool:\n",
        ),
        extra_edits=(
            ("scripts/mac_test/offload.py", Replacement(
                "    stamp = controller.capture_copy([*ssh_prefix(config),\n" +
                "        \"printf '%s\\\\n' \" + shlex.quote(commit.stdout.strip())\n" +
                "        + ' > \"$HOME/.claude/.build-target-script-commit\"'])\n",
                "    if not before_stamp():\n" +
                "        return False\n" +
                "    stamp = controller.capture_copy([*ssh_prefix(config),\n" +
                "        \"printf '%s\\\\n' \" + shlex.quote(commit.stdout.strip())\n" +
                "        + ' > \"$HOME/.claude/.build-target-script-commit\"'])\n",
            )),
            ("scripts/build_targets/build_targets.py", Replacement(
                "                        if not offload.copy_tracked_scripts(controller, config):\n" +
                "                            return 0\n" +
                "                        selected = replace(request, slot=claim.slot)\n" +
                "                        copied = offload.copy_tree_with_key(controller, config, selected, repository)\n" +
                "                        if isinstance(copied, offload.TreeCopyFailed):\n" +
                "                            return 0\n",
                "                        def copy_before_stamp() -> bool:\n" +
                "                            selected = replace(request, slot=claim.slot)\n" +
                "                            copied = offload.copy_tree_with_key(controller, config, selected, repository)\n" +
                "                            return not isinstance(copied, offload.TreeCopyFailed)\n" +
                "\n" +
                "                        if not offload.copy_tracked_scripts(controller, config, before_stamp=copy_before_stamp):\n" +
                "                            return 0\n",
            )),
        ),
    ),
    MoveSpec(
        "Probe recovery start and worker", 17,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_recovery_copies_an_absent_mirror_before_the_real_linux_shell_probe",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "                        selected = replace(request, slot=claim.slot)\n" +
            "                        copied = offload.copy_tree_with_key(controller, config, selected, repository)\n" +
            "                        if isinstance(copied, offload.TreeCopyFailed):\n" +
            "                            return 0\n" +
            "                        _ = offload.probe_mac(controller, config, repository, target.name, claim.slot,\n" +
            "                                              record_version_decline=False)\n",
            "                        _ = offload.probe_mac(controller, config, repository, target.name, claim.slot,\n" +
            "                                              record_version_decline=False)\n" +
            "                        selected = replace(request, slot=claim.slot)\n" +
            "                        copied = offload.copy_tree_with_key(controller, config, selected, repository)\n" +
            "                        if isinstance(copied, offload.TreeCopyFailed):\n" +
            "                            return 0\n",
        ),
    ),
    MoveSpec(
        "Probe recovery start and worker", 18,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_recovery_preserves_the_repository_decline_when_tools_still_differ",
        "scripts/build_targets/build_targets.py",
        CannotMove("The probe prepares the fence for the active claim. Release clears the identity and removes the pending-start record."),
    ),
    MoveSpec(
        "Probe recovery start and worker", 19,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_stopped_recovery_releases_its_claim_and_the_next_step_can_recover",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "                    finally:\n",
            "                    except offload.OffloadInterrupted as interrupted:\n" +
            "                        return 128 + interrupted.signal_number\n" +
            "                    finally:\n",
        ),
    ),
    MoveSpec(
        "Probe recovery start and worker", 20,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_stopped_recovery_releases_its_claim_and_the_next_step_can_recover",
        "scripts/build_targets/build_targets.py",
        CannotMove("The worker result ends this path. There is no later machine step."),
    ),
    MoveSpec(
        "command_probe_backoff", 3,
        "scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_probe_backoff_keeps_the_mac_linux_guest_backoff_without_a_probe",
        "scripts/build_targets/build_targets.py",
        CannotMove("The reachability probe needs the validated execution settings."),
    ),
    MoveSpec(
        "Admission provider dispatch", 2,
        "scripts.build_queue.test_placement.PlacementTests.test_mac_linux_candidate_checks_switch_backoff_and_the_latest_good_reading",
        "scripts/build_queue/admission_service.py",
        Replacement(
            "        if destination.provider == \"ssh\" and destination.target == \"mac-linux\":\n" +
            "            return self._read_mac_linux_guest(key)\n" +
            "        target = records.effective_target(destination.target, key.settings)\n" +
            "        if isinstance(target, records.UnregisteredTarget):\n" +
            "            return placement.HostEvidenceUnavailable(key, self.clock.now(), \"target is no longer configured\")\n",
            "        target = records.effective_target(destination.target, key.settings)\n" +
            "        if destination.provider == \"ssh\" and destination.target == \"mac-linux\":\n" +
            "            return self._read_mac_linux_guest(key)\n" +
            "        if isinstance(target, records.UnregisteredTarget):\n" +
            "            return placement.HostEvidenceUnavailable(key, self.clock.now(), \"target is no longer configured\")\n",
        ),
    ),
    MoveSpec(
        "Admission provider dispatch", 3,
        "scripts.build_queue.test_admission_service.PlacementStatusTests.test_placement_poll_sees_a_provider_settings_edit_after_the_timer_pass",
        "scripts/build_queue/admission_service.py",
        CannotMove("Transport resolution uses the selected target and configuration."),
    ),
    MoveSpec(
        "Admission provider dispatch", 6,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_mac_run_bypasses_repository_policy_without_cargo_manifest",
        "scripts/build_queue/admission_service.py",
        CannotMove("Unsupported commands have no entry in the shared policy map. The next policy call needs a supported command."),
    ),
    MoveSpec(
        "Admission shared macOS reading", 1,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_mac_cycle_reads_the_host_once_for_many_policy_keys",
        "scripts/build_queue/admission_service.py",
        Replacement(
            "        settings = eligibility.probe_settings(configuration)\n" +
            "        policies = self._mac_step_policies(target, configuration, cycle)\n" +
            "        setup_mirrors = sorted({policy.legacy_mirror_name for policy in policies.values()\n" +
            "                                if isinstance(policy, eligibility.KnownRepository)})\n",
            "        policies = self._mac_step_policies(target, configuration, cycle)\n" +
            "        setup_mirrors = sorted({policy.legacy_mirror_name for policy in policies.values()\n" +
            "                                if isinstance(policy, eligibility.KnownRepository)})\n" +
            "        settings = eligibility.probe_settings(configuration)\n",
        ),
    ),
    MoveSpec(
        "Admission shared macOS reading", 2,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_mac_cycle_reads_the_host_once_for_many_policy_keys",
        "scripts/build_queue/admission_service.py",
        Replacement(
            "        policies = self._mac_step_policies(target, configuration, cycle)\n" +
            "        setup_mirrors = sorted({policy.legacy_mirror_name for policy in policies.values()\n" +
            "                                if isinstance(policy, eligibility.KnownRepository)})\n" +
            "        paths = claim_state.state_paths(name)\n",
            "        paths = claim_state.state_paths(name)\n" +
            "        policies = self._mac_step_policies(target, configuration, cycle)\n" +
            "        setup_mirrors = sorted({policy.legacy_mirror_name for policy in policies.values()\n" +
            "                                if isinstance(policy, eligibility.KnownRepository)})\n",
        ),
    ),
    MoveSpec(
        "Admission shared macOS reading", 3,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_mac_cycle_reads_the_host_once_for_many_policy_keys",
        "scripts/build_queue/admission_service.py",
        CannotMove("The state lock uses the resolved claim directory."),
    ),
    MoveSpec(
        "Admission shared macOS reading", 4,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_mac_cycle_includes_a_cleanup_claim_written_during_ssh",
        "scripts/build_queue/admission_service.py",
        Replacement(
            "        mirrors = sorted({mirror.mirror_name for claim in probed_claims.values()\n" +
            "                          if claim.record.get(\"remote_host\") == settings.host\n" +
            "                          and not claim.record.get(\"cleanup_pending\", False)\n" +
            "                          and isinstance(mirror := claim_state.saved_mac_repository(claim.record),\n" +
            "                                         claim_state.MacMirrorIdentity)})\n",
            "            mirrors = sorted({mirror.mirror_name for claim in probed_claims.values()\n" +
            "                              if claim.record.get(\"remote_host\") == settings.host\n" +
            "                              and not claim.record.get(\"cleanup_pending\", False)\n" +
            "                              and isinstance(mirror := claim_state.saved_mac_repository(claim.record),\n" +
            "                                             claim_state.MacMirrorIdentity)})\n",
        ),
    ),
    MoveSpec(
        "Admission shared macOS reading", 5,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_mac_cycle_includes_a_cleanup_claim_written_during_ssh",
        "scripts/build_queue/admission_service.py",
        CannotMove("The off check needs the set of mirrors that require observation."),
    ),
    MoveSpec(
        "Admission shared macOS reading", 7,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_good_mac_probe_ends_active_backoff",
        "scripts/build_queue/admission_service.py",
        Replacement(
            "        if not isinstance(eligibility.read_backoff(time.time(), target), eligibility.ActiveBackoff):\n" +
            "            return False\n" +
            "        with self.mac_recovery_lock:\n" +
            "            if self.clock.monotonic() < self.mac_recovery_retry_at.get(target, 0):\n",
            "        with self.mac_recovery_lock:\n" +
            "            if not isinstance(eligibility.read_backoff(time.time(), target), eligibility.ActiveBackoff):\n" +
            "                return False\n" +
            "            if self.clock.monotonic() < self.mac_recovery_retry_at.get(target, 0):\n",
        ),
    ),
    MoveSpec(
        "Admission shared macOS reading", 8,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_good_mac_probe_ends_active_backoff",
        "scripts/build_queue/admission_service.py",
        Replacement(
            "        with self.mac_recovery_lock:\n" +
            "            if self.clock.monotonic() < self.mac_recovery_retry_at.get(target, 0):\n" +
            "                return False\n" +
            "            self.mac_recovery_retry_at[target] = float(\"inf\")\n" +
            "            return True\n",
            "        if self.clock.monotonic() < self.mac_recovery_retry_at.get(target, 0):\n" +
            "            return False\n" +
            "        with self.mac_recovery_lock:\n" +
            "            self.mac_recovery_retry_at[target] = float(\"inf\")\n" +
            "            return True\n",
        ),
    ),
    MoveSpec(
        "Admission shared macOS reading", 9,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_good_mac_probe_ends_active_backoff",
        "scripts/build_queue/admission_service.py",
        Replacement(
            "    def _begin_mac_backoff_probe(self, target: str) -> bool:\n" +
            "        \"\"\"Allow one recovery probe per target in each waiting pass interval.\"\"\"\n" +
            "        from scripts.mac_test import eligibility\n" +
            "\n" +
            "        if not isinstance(eligibility.read_backoff(time.time(), target), eligibility.ActiveBackoff):\n" +
            "            return False\n" +
            "        with self.mac_recovery_lock:\n" +
            "            if self.clock.monotonic() < self.mac_recovery_retry_at.get(target, 0):\n" +
            "                return False\n" +
            "            self.mac_recovery_retry_at[target] = float(\"inf\")\n" +
            "            return True\n" +
            "\n" +
            "    def _request_mac_disk_recovery(self, host: str, request: MacDiskRecoveryRequest) -> MacDiskRecoveryState:\n" +
            "        \"\"\"Read the recovery state and start a sweep if requested.\"\"\"\n" +
            "        from scripts.build_targets.build_targets import MacDiskRecoveryActive, MacDiskRecoveryInactive, MacDiskSweep\n" +
            "\n" +
            "        def recover(sweep: Callable[[], None]) -> None:\n" +
            "            try:\n" +
            "                sweep()\n" +
            "            except (OSError, ValueError) as error:\n" +
            "                print(f\"memory admission: Mac disk recovery failed: {error}\", file=sys.stderr)\n" +
            "            finally:\n" +
            "                with self.mac_recovery_lock:\n" +
            "                    del self.mac_disk_recoveries[host]\n" +
            "                    # The immediate probe can still report low disk space.\n" +
            "                    self.mac_disk_retry_at[host] = self.clock.monotonic() + self._waiting_pass_interval()\n" +
            "                    for (provider, _), worker in self.host_targets.items():\n" +
            "                        if provider == \"mac\":\n" +
            "                            worker.expedite_all()\n" +
            "\n" +
            "        with self.mac_recovery_lock:\n" +
            "            active = self.mac_disk_recoveries.get(host)\n" +
            "            if active is not None:\n" +
            "                disk = request.disk if isinstance(request, MacDiskSweep) else active\n" +
            "                return MacDiskRecoveryActive(disk)\n" +
            "            if (not isinstance(request, MacDiskSweep) or self.closed\n" +
            "                    or self.clock.monotonic() < self.mac_disk_retry_at.get(host, 0)):\n" +
            "                return MacDiskRecoveryInactive()\n" +
            "            self.mac_disk_recoveries[host] = request.disk\n" +
            "            try:\n" +
            "                threading.Thread(target=recover, args=(request.run,), name=\"mac-disk-recovery\", daemon=True).start()\n" +
            "            except RuntimeError:\n" +
            "                del self.mac_disk_recoveries[host]\n" +
            "                raise\n" +
            "            return MacDiskRecoveryActive(request.disk)\n" +
            "\n" +
            "    def _mac_step_policies(self, target: target_config.LocalTarget | target_config.SshTarget,\n" +
            "                           configuration: conf.ConfigRead, cycle: _MacHostProbeCycle,\n" +
            "                           ) -> dict[placement.HostEvidenceKey, _MacStepPolicy]:\n" +
            "        \"\"\"Select the mirrors required by the steps in this cycle.\"\"\"\n" +
            "        from scripts.build_targets import build_targets\n" +
            "        from scripts.mac_test import eligibility\n" +
            "\n" +
            "        policies: dict[placement.HostEvidenceKey, _MacStepPolicy] = {}\n" +
            "        for key in cycle.keys:\n" +
            "            sent = key.command_kind\n" +
            "            kind = eligibility.recorded_step_kind(key.step) if isinstance(sent, placement.CommandKindNotSent) else sent\n" +
            "            if kind in placement.STEP_COMMAND_KINDS:\n" +
            "                try:\n" +
            "                    policies[key] = build_targets.step_policy(target, Path(key.repository), key.package, kind,\n" +
            "                        backoff=eligibility.NO_BACKOFF, configuration=configuration)\n" +
            "                except (OSError, UnicodeError, ValueError) as error:\n" +
            "                    policies[key] = placement.HostEvidenceUnavailable(key, cycle.observed_at, str(error))\n" +
            "        return policies\n" +
            "\n" +
            "    def _read_mac_host(self, target: target_config.LocalTarget | target_config.SshTarget,\n" +
            "                       configuration: conf.ConfigRead, cycle: _MacHostProbeCycle) -> _MacHostReading:\n" +
            "        \"\"\"Read the Mac once and refresh the local claims after SSH.\"\"\"\n" +
            "        from scripts.mac_test import claim_state, eligibility\n" +
            "\n" +
            "        name = target.name\n" +
            "        settings = eligibility.probe_settings(configuration)\n" +
            "        policies = self._mac_step_policies(target, configuration, cycle)\n" +
            "        setup_mirrors = sorted({policy.legacy_mirror_name for policy in policies.values()\n" +
            "                                if isinstance(policy, eligibility.KnownRepository)})\n" +
            "        paths = claim_state.state_paths(name)\n" +
            "        with claim_state.locked(paths.lock):\n" +
            "            probed_claims = {claim.path: claim for claim in claim_state.read_claims(paths)}\n" +
            "        mirrors = sorted({mirror.mirror_name for claim in probed_claims.values()\n" +
            "                          if claim.record.get(\"remote_host\") == settings.host\n" +
            "                          and not claim.record.get(\"cleanup_pending\", False)\n" +
            "                          and isinstance(mirror := claim_state.saved_mac_repository(claim.record),\n" +
            "                                         claim_state.MacMirrorIdentity)})\n" +
            "        probe = self._probe_mac_host(name, settings, mirrors, setup_mirrors)\n" +
            "        with claim_state.locked(paths.lock):\n" +
            "            claims, _ = claim_state.sweep_mac_replacements(paths, claim_state.read_claims(paths))\n" +
            "        return _MacHostReading(cycle.observed_at, settings, policies, claims, probed_claims, probe)\n" +
            "\n" +
            "    def _probe_mac_host(self, name: str, settings: eligibility.SshProbeSettings, mirrors: list[str],\n" +
            "                        setup_mirrors: list[eligibility.LegacyMirrorName],\n" +
            "                        ) -> offload.MacHostProbeSnapshot | _MacHostExcluded:\n" +
            "        \"\"\"Run one shared command when the host permits a probe.\"\"\"\n" +
            "        from scripts.mac_test import eligibility, offload\n" +
            "\n" +
            "        configuration = settings.configuration\n" +
            "        if not configuration.value(\"offload\", conf.on_off) and not mirrors:\n" +
            "            return _MacHostExcluded(\"off\")\n" +
            "        recover = self._begin_mac_backoff_probe(name)\n" +
            "        try:\n" +
            "            if not recover and isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff):\n" +
            "                return _MacHostExcluded(\"backoff\")\n" +
            "            probe = offload.probe_mac_host(offload.ProcessController(), settings, name, mirrors,\n" +
            "                                           setup_mirrors=setup_mirrors)\n",
            "    def _begin_mac_backoff_probe(self, target: str, *, before_mark: Callable[[], None] = lambda: None) -> bool:\n" +
            "        \"\"\"Allow one recovery probe per target in each waiting pass interval.\"\"\"\n" +
            "        from scripts.mac_test import eligibility\n" +
            "\n" +
            "        if not isinstance(eligibility.read_backoff(time.time(), target), eligibility.ActiveBackoff):\n" +
            "            return False\n" +
            "        with self.mac_recovery_lock:\n" +
            "            if self.clock.monotonic() < self.mac_recovery_retry_at.get(target, 0):\n" +
            "                return False\n" +
            "            before_mark()\n" +
            "            self.mac_recovery_retry_at[target] = float(\"inf\")\n" +
            "            return True\n" +
            "\n" +
            "    def _request_mac_disk_recovery(self, host: str, request: MacDiskRecoveryRequest) -> MacDiskRecoveryState:\n" +
            "        \"\"\"Read the recovery state and start a sweep if requested.\"\"\"\n" +
            "        from scripts.build_targets.build_targets import MacDiskRecoveryActive, MacDiskRecoveryInactive, MacDiskSweep\n" +
            "\n" +
            "        def recover(sweep: Callable[[], None]) -> None:\n" +
            "            try:\n" +
            "                sweep()\n" +
            "            except (OSError, ValueError) as error:\n" +
            "                print(f\"memory admission: Mac disk recovery failed: {error}\", file=sys.stderr)\n" +
            "            finally:\n" +
            "                with self.mac_recovery_lock:\n" +
            "                    del self.mac_disk_recoveries[host]\n" +
            "                    # The immediate probe can still report low disk space.\n" +
            "                    self.mac_disk_retry_at[host] = self.clock.monotonic() + self._waiting_pass_interval()\n" +
            "                    for (provider, _), worker in self.host_targets.items():\n" +
            "                        if provider == \"mac\":\n" +
            "                            worker.expedite_all()\n" +
            "\n" +
            "        with self.mac_recovery_lock:\n" +
            "            active = self.mac_disk_recoveries.get(host)\n" +
            "            if active is not None:\n" +
            "                disk = request.disk if isinstance(request, MacDiskSweep) else active\n" +
            "                return MacDiskRecoveryActive(disk)\n" +
            "            if (not isinstance(request, MacDiskSweep) or self.closed\n" +
            "                    or self.clock.monotonic() < self.mac_disk_retry_at.get(host, 0)):\n" +
            "                return MacDiskRecoveryInactive()\n" +
            "            self.mac_disk_recoveries[host] = request.disk\n" +
            "            try:\n" +
            "                threading.Thread(target=recover, args=(request.run,), name=\"mac-disk-recovery\", daemon=True).start()\n" +
            "            except RuntimeError:\n" +
            "                del self.mac_disk_recoveries[host]\n" +
            "                raise\n" +
            "            return MacDiskRecoveryActive(request.disk)\n" +
            "\n" +
            "    def _mac_step_policies(self, target: target_config.LocalTarget | target_config.SshTarget,\n" +
            "                           configuration: conf.ConfigRead, cycle: _MacHostProbeCycle,\n" +
            "                           ) -> dict[placement.HostEvidenceKey, _MacStepPolicy]:\n" +
            "        \"\"\"Select the mirrors required by the steps in this cycle.\"\"\"\n" +
            "        from scripts.build_targets import build_targets\n" +
            "        from scripts.mac_test import eligibility\n" +
            "\n" +
            "        policies: dict[placement.HostEvidenceKey, _MacStepPolicy] = {}\n" +
            "        for key in cycle.keys:\n" +
            "            sent = key.command_kind\n" +
            "            kind = eligibility.recorded_step_kind(key.step) if isinstance(sent, placement.CommandKindNotSent) else sent\n" +
            "            if kind in placement.STEP_COMMAND_KINDS:\n" +
            "                try:\n" +
            "                    policies[key] = build_targets.step_policy(target, Path(key.repository), key.package, kind,\n" +
            "                        backoff=eligibility.NO_BACKOFF, configuration=configuration)\n" +
            "                except (OSError, UnicodeError, ValueError) as error:\n" +
            "                    policies[key] = placement.HostEvidenceUnavailable(key, cycle.observed_at, str(error))\n" +
            "        return policies\n" +
            "\n" +
            "    def _read_mac_host(self, target: target_config.LocalTarget | target_config.SshTarget,\n" +
            "                       configuration: conf.ConfigRead, cycle: _MacHostProbeCycle) -> _MacHostReading:\n" +
            "        \"\"\"Read the Mac once and refresh the local claims after SSH.\"\"\"\n" +
            "        from scripts.mac_test import claim_state, eligibility\n" +
            "\n" +
            "        name = target.name\n" +
            "        settings = eligibility.probe_settings(configuration)\n" +
            "        policies = self._mac_step_policies(target, configuration, cycle)\n" +
            "        setup_mirrors = sorted({policy.legacy_mirror_name for policy in policies.values()\n" +
            "                                if isinstance(policy, eligibility.KnownRepository)})\n" +
            "        paths = claim_state.state_paths(name)\n" +
            "        with claim_state.locked(paths.lock):\n" +
            "            probed_claims = {claim.path: claim for claim in claim_state.read_claims(paths)}\n" +
            "        mirrors = sorted({mirror.mirror_name for claim in probed_claims.values()\n" +
            "                          if claim.record.get(\"remote_host\") == settings.host\n" +
            "                          and not claim.record.get(\"cleanup_pending\", False)\n" +
            "                          and isinstance(mirror := claim_state.saved_mac_repository(claim.record),\n" +
            "                                         claim_state.MacMirrorIdentity)})\n" +
            "        probe = self._probe_mac_host(name, settings, mirrors, setup_mirrors)\n" +
            "        with claim_state.locked(paths.lock):\n" +
            "            claims, _ = claim_state.sweep_mac_replacements(paths, claim_state.read_claims(paths))\n" +
            "        return _MacHostReading(cycle.observed_at, settings, policies, claims, probed_claims, probe)\n" +
            "\n" +
            "    def _probe_mac_host(self, name: str, settings: eligibility.SshProbeSettings, mirrors: list[str],\n" +
            "                        setup_mirrors: list[eligibility.LegacyMirrorName],\n" +
            "                        ) -> offload.MacHostProbeSnapshot | _MacHostExcluded:\n" +
            "        \"\"\"Run one shared command when the host permits a probe.\"\"\"\n" +
            "        from scripts.mac_test import eligibility, offload\n" +
            "\n" +
            "        configuration = settings.configuration\n" +
            "        if not configuration.value(\"offload\", conf.on_off) and not mirrors:\n" +
            "            return _MacHostExcluded(\"off\")\n" +
            "        early_probe: offload.MacHostProbeSnapshot | offload.UnavailableProbe | None = None\n" +
            "\n" +
            "        def probe_before_mark() -> None:\n" +
            "            nonlocal early_probe\n" +
            "            early_probe = offload.probe_mac_host(offload.ProcessController(), settings, name, mirrors,\n" +
            "                                                setup_mirrors=setup_mirrors)\n" +
            "\n" +
            "        recover = self._begin_mac_backoff_probe(name, before_mark=probe_before_mark)\n" +
            "        try:\n" +
            "            if not recover and isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff):\n" +
            "                return _MacHostExcluded(\"backoff\")\n" +
            "            probe = (early_probe if early_probe is not None else\n" +
            "                     offload.probe_mac_host(offload.ProcessController(), settings, name, mirrors,\n" +
            "                                            setup_mirrors=setup_mirrors))\n",
        ),
    ),
    MoveSpec(
        "Admission shared macOS reading", 10,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_mac_cycle_reads_the_host_once_for_many_policy_keys",
        "scripts/build_queue/admission_service.py",
        Replacement(
            "            if not recover and isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff):\n" +
            "                return _MacHostExcluded(\"backoff\")\n" +
            "            probe = offload.probe_mac_host(offload.ProcessController(), settings, name, mirrors,\n" +
            "                                           setup_mirrors=setup_mirrors)\n",
            "            probe = offload.probe_mac_host(offload.ProcessController(), settings, name, mirrors,\n" +
            "                                           setup_mirrors=setup_mirrors)\n" +
            "            if not recover and isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff):\n" +
            "                return _MacHostExcluded(\"backoff\")\n",
        ),
    ),
    MoveSpec(
        "Admission shared macOS reading", 11,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_mac_cycle_reads_the_host_once_for_many_policy_keys",
        "scripts/build_queue/admission_service.py",
        Replacement(
            "            probe = offload.probe_mac_host(offload.ProcessController(), settings, name, mirrors,\n" +
            "                                           setup_mirrors=setup_mirrors)\n" +
            "            if isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff):\n" +
            "                return _MacHostExcluded(\"backoff\")\n",
            "            if isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff):\n" +
            "                return _MacHostExcluded(\"backoff\")\n" +
            "            probe = offload.probe_mac_host(offload.ProcessController(), settings, name, mirrors,\n" +
            "                                           setup_mirrors=setup_mirrors)\n",
        ),
    ),
    MoveSpec(
        "Admission shared macOS reading", 13,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_mac_backoff_probes_each_target_once_across_policy_keys",
        "scripts/build_queue/admission_service.py",
        Replacement(
            "        try:\n" +
            "            if not recover and isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff):\n" +
            "                return _MacHostExcluded(\"backoff\")\n" +
            "            probe = offload.probe_mac_host(offload.ProcessController(), settings, name, mirrors,\n" +
            "                                           setup_mirrors=setup_mirrors)\n" +
            "            if isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff):\n" +
            "                return _MacHostExcluded(\"backoff\")\n" +
            "            if isinstance(probe, offload.UnavailableProbe):\n" +
            "                offload.write_backoff(time.time() + configuration.number(\"unreachable_backoff_s\"), name, wait=not recover)\n" +
            "                return _MacHostExcluded(\"unreachable\")\n" +
            "            return probe\n" +
            "        finally:\n" +
            "            if recover:\n",
            "        retry_saved = False\n" +
            "        try:\n" +
            "            if not recover and isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff):\n" +
            "                return _MacHostExcluded(\"backoff\")\n" +
            "            probe = offload.probe_mac_host(offload.ProcessController(), settings, name, mirrors,\n" +
            "                                           setup_mirrors=setup_mirrors)\n" +
            "            if isinstance(eligibility.read_backoff(time.time(), name), eligibility.ActiveBackoff):\n" +
            "                return _MacHostExcluded(\"backoff\")\n" +
            "            if isinstance(probe, offload.UnavailableProbe):\n" +
            "                if recover:\n" +
            "                    with self.mac_recovery_lock:\n" +
            "                        self.mac_recovery_retry_at[name] = self.clock.monotonic() + self._waiting_pass_interval()\n" +
            "                    retry_saved = True\n" +
            "                offload.write_backoff(time.time() + configuration.number(\"unreachable_backoff_s\"), name, wait=not recover)\n" +
            "                return _MacHostExcluded(\"unreachable\")\n" +
            "            return probe\n" +
            "        finally:\n" +
            "            if recover and not retry_saved:\n",
        ),
    ),
    MoveSpec(
        "Admission shared macOS reading", 14,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_good_mac_probe_ends_active_backoff",
        "scripts/build_queue/admission_service.py",
        Replacement(
            "        finally:\n" +
            "            if recover:\n" +
            "                with self.mac_recovery_lock:\n" +
            "                    self.mac_recovery_retry_at[name] = self.clock.monotonic() + self._waiting_pass_interval()\n",
            "        finally:\n" +
            "            if recover:\n" +
            "                self.mac_recovery_retry_at[name] = self.clock.monotonic() + self._waiting_pass_interval()\n" +
            "                with self.mac_recovery_lock:\n" +
            "                    pass\n",
        ),
    ),
    MoveSpec(
        "Admission shared macOS reading", 15,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_mac_cycle_includes_a_cleanup_claim_written_during_ssh",
        "scripts/build_queue/admission_service.py",
        Replacement(
            "        with claim_state.locked(paths.lock):\n" +
            "            claims, _ = claim_state.sweep_mac_replacements(paths, claim_state.read_claims(paths))\n" +
            "        return _MacHostReading(cycle.observed_at, settings, policies, claims, probed_claims, probe)\n",
            "        latest_claims = claim_state.read_claims(paths)\n" +
            "        with claim_state.locked(paths.lock):\n" +
            "            claims, _ = claim_state.sweep_mac_replacements(paths, latest_claims)\n" +
            "        return _MacHostReading(cycle.observed_at, settings, policies, claims, probed_claims, probe)\n",
        ),
    ),
    MoveSpec(
        "Admission shared macOS reading", 16,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_mac_cycle_includes_a_cleanup_claim_written_during_ssh",
        "scripts/build_queue/admission_service.py",
        CannotMove("The per-key policy reader uses the shared result that this refresh completes."),
    ),
    MoveSpec(
        "Admission shared macOS reading", 18,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_mac_cycle_keeps_the_session_block_for_each_key",
        "scripts/build_queue/admission_service.py",
        CannotMove("The blocked exit needs the capacity result."),
    ),
    MoveSpec(
        "Admission shared macOS reading", 19,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_mac_cycle_keeps_the_session_block_for_each_key",
        "scripts/build_queue/admission_service.py",
        Replacement(
            "        if capacity == \"blocked\":\n" +
            "            return target_config.ExcludedTarget(target, capacity)\n" +
            "        if isinstance(reading.probe, _MacHostExcluded):\n" +
            "            return target_config.ExcludedTarget(target, reading.probe.reason)\n" +
            "        if reading.probe.setup.get(repository.legacy_mirror_name) is not offload.MacMirrorSetup.READY:\n" +
            "            return target_config.ExcludedTarget(target, \"copy\")\n" +
            "        answer = build_targets.mac_disk_recovery_eligibility(\n" +
            "            target, reading.settings, repository, reading.probe.disk, self._request_mac_disk_recovery)\n",
            "        if isinstance(reading.probe, _MacHostExcluded):\n" +
            "            if capacity == \"blocked\":\n" +
            "                return target_config.ExcludedTarget(target, capacity)\n" +
            "            return target_config.ExcludedTarget(target, reading.probe.reason)\n" +
            "        if reading.probe.setup.get(repository.legacy_mirror_name) is not offload.MacMirrorSetup.READY:\n" +
            "            if capacity == \"blocked\":\n" +
            "                return target_config.ExcludedTarget(target, capacity)\n" +
            "            return target_config.ExcludedTarget(target, \"copy\")\n" +
            "        answer = build_targets.mac_disk_recovery_eligibility(\n" +
            "            target, reading.settings, repository, reading.probe.disk, self._request_mac_disk_recovery)\n" +
            "        if capacity == \"blocked\":\n" +
            "            return target_config.ExcludedTarget(target, capacity)\n",
        ),
    ),
    MoveSpec(
        "Admission shared macOS reading", 20,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_another_mac_key_gets_fresh_disk_evidence_during_the_sweep",
        "scripts/build_queue/admission_service.py",
        CannotMove("Claim attribution runs in a separate function and has no dependency on the eligibility result."),
    ),
    MoveSpec(
        "Admission shared macOS reading", 21,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_mac_cycle_includes_a_cleanup_claim_written_during_ssh",
        "scripts/build_queue/admission_service.py",
        CannotMove("This decision ends claim attribution. There is no later machine step."),
    ),
    MoveSpec(
        "Admission Mac disk recovery callback", 1,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_mac_disk_probe_returns_pending_before_the_sweep_ends",
        "scripts/build_queue/admission_service.py",
        Replacement(
            "        with self.mac_recovery_lock:\n" +
            "            active = self.mac_disk_recoveries.get(host)\n" +
            "            if active is not None:\n" +
            "                disk = request.disk if isinstance(request, MacDiskSweep) else active\n" +
            "                return MacDiskRecoveryActive(disk)\n",
            "        active = self.mac_disk_recoveries.get(host)\n" +
            "        with self.mac_recovery_lock:\n" +
            "            if active is not None:\n" +
            "                disk = request.disk if isinstance(request, MacDiskSweep) else active\n" +
            "                return MacDiskRecoveryActive(disk)\n",
        ),
    ),
    MoveSpec(
        "Admission Mac disk recovery callback", 2,
        "scripts.build_queue.test_admission_service.LocalHoldPlacementTests.test_mac_disk_probe_returns_pending_before_the_sweep_ends",
        "scripts/build_queue/admission_service.py",
        Replacement(
            "        def recover(sweep: Callable[[], None]) -> None:\n" +
            "            try:\n" +
            "                sweep()\n" +
            "            except (OSError, ValueError) as error:\n" +
            "                print(f\"memory admission: Mac disk recovery failed: {error}\", file=sys.stderr)\n" +
            "            finally:\n" +
            "                with self.mac_recovery_lock:\n" +
            "                    del self.mac_disk_recoveries[host]\n" +
            "                    # The immediate probe can still report low disk space.\n" +
            "                    self.mac_disk_retry_at[host] = self.clock.monotonic() + self._waiting_pass_interval()\n" +
            "                    for (provider, _), worker in self.host_targets.items():\n" +
            "                        if provider == \"mac\":\n" +
            "                            worker.expedite_all()\n" +
            "\n" +
            "        with self.mac_recovery_lock:\n" +
            "            active = self.mac_disk_recoveries.get(host)\n" +
            "            if active is not None:\n" +
            "                disk = request.disk if isinstance(request, MacDiskSweep) else active\n" +
            "                return MacDiskRecoveryActive(disk)\n" +
            "            if (not isinstance(request, MacDiskSweep) or self.closed\n" +
            "                    or self.clock.monotonic() < self.mac_disk_retry_at.get(host, 0)):\n" +
            "                return MacDiskRecoveryInactive()\n" +
            "            self.mac_disk_recoveries[host] = request.disk\n" +
            "            try:\n" +
            "                threading.Thread(target=recover, args=(request.run,), name=\"mac-disk-recovery\", daemon=True).start()\n" +
            "            except RuntimeError:\n" +
            "                del self.mac_disk_recoveries[host]\n" +
            "                raise\n",
            "        def recover() -> None:\n" +
            "            start_sweep.wait()\n" +
            "            try:\n" +
            "                request.run()\n" +
            "            except (OSError, ValueError) as error:\n" +
            "                print(f\"memory admission: Mac disk recovery failed: {error}\", file=sys.stderr)\n" +
            "            finally:\n" +
            "                with self.mac_recovery_lock:\n" +
            "                    del self.mac_disk_recoveries[host]\n" +
            "                    # The immediate probe can still report low disk space.\n" +
            "                    self.mac_disk_retry_at[host] = self.clock.monotonic() + self._waiting_pass_interval()\n" +
            "                    for (provider, _), worker in self.host_targets.items():\n" +
            "                        if provider == \"mac\":\n" +
            "                            worker.expedite_all()\n" +
            "\n" +
            "        with self.mac_recovery_lock:\n" +
            "            active = self.mac_disk_recoveries.get(host)\n" +
            "            if active is not None:\n" +
            "                disk = request.disk if isinstance(request, MacDiskSweep) else active\n" +
            "                return MacDiskRecoveryActive(disk)\n" +
            "            if (not isinstance(request, MacDiskSweep) or self.closed\n" +
            "                    or self.clock.monotonic() < self.mac_disk_retry_at.get(host, 0)):\n" +
            "                return MacDiskRecoveryInactive()\n" +
            "            start_sweep = threading.Event()\n" +
            "            threading.Thread(target=recover, name=\"mac-disk-recovery\", daemon=True).start()\n" +
            "            start_sweep.set()\n" +
            "            self.mac_disk_recoveries[host] = request.disk\n",
        ),
    ),
    MoveSpec(
        "Admission mac-linux guest", 1,
        "scripts.build_queue.test_placement.PlacementTests.test_mac_linux_candidate_checks_switch_backoff_and_the_latest_good_reading",
        "scripts/build_queue/admission_service.py",
        Replacement(
            "    try:\n" +
            "        registry = _provider_configuration().read(\"build_targets\")\n" +
            "        target = records.effective_target(eligibility.MAC_LINUX_TARGET,\n" +
            "            placement.ConfiguredProviderSettings(), configuration=registry)\n" +
            "        if not isinstance(target, target_config.SshTarget):\n" +
            "            return placement.TemporaryExclusion(\"mac_linux_unregistered\")\n" +
            "        if target.platform != \"linux\":\n" +
            "            return placement.TemporaryExclusion(\"mac_linux_settings_unreadable\")\n" +
            "        if not eligibility.mac_linux_enabled(registry):\n" +
            "            return placement.TemporaryExclusion(\"mac_linux_off\")\n" +
            "    except (OSError, ValueError):\n" +
            "        return placement.TemporaryExclusion(\"mac_linux_settings_unreadable\")\n" +
            "    try:\n" +
            "        backoff = eligibility.read_backoff(now, eligibility.MAC_LINUX_TARGET, strict=True)\n",
            "    backoff_error: Exception | None = None\n" +
            "    try:\n" +
            "        backoff = eligibility.read_backoff(now, eligibility.MAC_LINUX_TARGET, strict=True)\n" +
            "    except (target_config.ConfigError, OSError) as error:\n" +
            "        backoff_error = error\n" +
            "    try:\n" +
            "        registry = _provider_configuration().read(\"build_targets\")\n" +
            "        target = records.effective_target(eligibility.MAC_LINUX_TARGET,\n" +
            "            placement.ConfiguredProviderSettings(), configuration=registry)\n" +
            "        if not isinstance(target, target_config.SshTarget):\n" +
            "            return placement.TemporaryExclusion(\"mac_linux_unregistered\")\n" +
            "        if target.platform != \"linux\":\n" +
            "            return placement.TemporaryExclusion(\"mac_linux_settings_unreadable\")\n" +
            "        if not eligibility.mac_linux_enabled(registry):\n" +
            "            return placement.TemporaryExclusion(\"mac_linux_off\")\n" +
            "    except (OSError, ValueError):\n" +
            "        return placement.TemporaryExclusion(\"mac_linux_settings_unreadable\")\n" +
            "    try:\n" +
            "        if backoff_error is not None:\n" +
            "            raise backoff_error\n",
        ),
    ),
    MoveSpec(
        "Admission mac-linux guest", 2,
        "scripts.build_queue.test_placement.PlacementTests.test_mac_linux_candidate_checks_switch_backoff_and_the_latest_good_reading",
        "scripts/build_queue/admission_service.py",
        Replacement(
            "    try:\n" +
            "        backoff = eligibility.read_backoff(now, eligibility.MAC_LINUX_TARGET, strict=True)\n" +
            "        if isinstance(backoff, eligibility.ActiveBackoff):\n" +
            "            return placement.TemporaryExclusion(\"mac_linux_backoff\")\n" +
            "        if isinstance(backoff, eligibility.UnreadableBackoff):\n" +
            "            return placement.TemporaryExclusion(\"mac_linux_backoff_unreadable\")\n" +
            "        failed_at = eligibility.backoff_path(eligibility.MAC_LINUX_TARGET).stat().st_mtime\n" +
            "    except target_config.ConfigError:\n" +
            "        return placement.TemporaryExclusion(\"mac_linux_unregistered\")\n" +
            "    except FileNotFoundError:\n" +
            "        failed_at = float(\"-inf\")\n" +
            "    except OSError:\n" +
            "        return placement.TemporaryExclusion(\"mac_linux_backoff_unreadable\")\n" +
            "    return MacLinuxReadyForProbe(registry, failed_at)\n",
            "    try:\n" +
            "        try:\n" +
            "            failed_at = eligibility.backoff_path(eligibility.MAC_LINUX_TARGET).stat().st_mtime\n" +
            "        except FileNotFoundError:\n" +
            "            failed_at = float(\"-inf\")\n" +
            "        backoff = eligibility.read_backoff(now, eligibility.MAC_LINUX_TARGET, strict=True)\n" +
            "        if isinstance(backoff, eligibility.ActiveBackoff):\n" +
            "            return placement.TemporaryExclusion(\"mac_linux_backoff\")\n" +
            "        if isinstance(backoff, eligibility.UnreadableBackoff):\n" +
            "            return placement.TemporaryExclusion(\"mac_linux_backoff_unreadable\")\n" +
            "    except target_config.ConfigError:\n" +
            "        return placement.TemporaryExclusion(\"mac_linux_unregistered\")\n" +
            "    except OSError:\n" +
            "        return placement.TemporaryExclusion(\"mac_linux_backoff_unreadable\")\n" +
            "    return MacLinuxReadyForProbe(registry, failed_at)\n",
        ),
    ),
    MoveSpec(
        "Admission mac-linux guest", 8,
        "scripts.build_queue.test_placement.PlacementTests.test_a_guest_reading_after_backoff_can_restore_a_waiting_guest",
        "scripts/build_targets/mac_linux.py",
        CannotMove("The allowed and no-answer returns end guest evidence publication."),
    ),
    MoveSpec(
        "Hana claim_assigned", 6,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_settled_attempt_cannot_commit_another_lifecycle_claim",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "        if execution_command_settled(controller.directory, execution):\n" +
            "            return HanaClaimRefused('The Hana attempt already has a settled command path')\n" +
            "        if held:\n" +
            "            # An existing target claim never creates another demand start for this assignment.\n" +
            "            status = controller.claim_status(execution)\n" +
            "            result = box.ClaimCommitted(status.claim) if isinstance(status, box.ClaimWaiting) else status\n",
            "        status = controller.claim_status(execution) if held else None\n" +
            "        if execution_command_settled(controller.directory, execution):\n" +
            "            return HanaClaimRefused('The Hana attempt already has a settled command path')\n" +
            "        if status is not None:\n" +
            "            result = box.ClaimCommitted(status.claim) if isinstance(status, box.ClaimWaiting) else status\n",
        ),
    ),
    MoveSpec(
        "Hana claim_assigned", 7,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_start_timeout_retains_exact_capacity",
        "scripts/aws_target/hana_box.py",
        CannotMove("The image check uses the deployment identity from the lifecycle read. Moving the read outside the lock changes this row alone."),
    ),
    MoveSpec(
        "Hana claim_assigned", 8,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_missing_image_digest_excludes_the_box_before_assignment",
        "scripts/aws_target/hana_box.py",
        CannotMove("The new-claim lock belongs to the branch with no existing claim."),
    ),
    MoveSpec(
        "Hana claim_assigned", 9,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_claim_waits_for_a_controller_tick",
        "scripts/aws_target/hana_box.py",
        Replacement(
            "        with hana_work_lock(self.directory) as access:\n" +
            "            if access is file_lock.LockResult.BUSY:\n" +
            "                return HanaResourcesHeld()\n" +
            "            if hana_replacement_record.held(self.directory):\n" +
            "                return ClaimRefused(hana_replacement_record.HELD)\n" +
            "            if assigned:\n" +
            "                self._bind_execution(execution)\n",
            "        with hana_work_lock(self.directory) as access:\n" +
            "            if assigned:\n" +
            "                self._bind_execution(execution)\n" +
            "            if access is file_lock.LockResult.BUSY:\n" +
            "                return HanaResourcesHeld()\n" +
            "            if hana_replacement_record.held(self.directory):\n" +
            "                return ClaimRefused(hana_replacement_record.HELD)\n",
        ),
    ),
    MoveSpec(
        "Hana claim_assigned", 16,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_adoption_and_renewal_keep_the_boot_generation",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The pending write uses the adoption check to choose the record type."),
    ),
    MoveSpec(
        "Hana claim_assigned", 17,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_start_timeout_retains_exact_capacity",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "            write_text_atomic(path, json.dumps(record) + '\\n')\n" +
            "            deadline = result.claim.requested_at + conf.read(transport.settings).whole('start_timeout_seconds')\n",
            "            deadline = result.claim.requested_at + conf.read(transport.settings).whole('start_timeout_seconds')\n" +
            "            write_text_atomic(path, json.dumps(record) + '\\n')\n",
        ),
    ),
    MoveSpec(
        "Hana claim_assigned", 18,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_start_timeout_retains_exact_capacity",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The adoption write belongs to the branch with a ready claim. The pending branch returns its deadline."),
    ),
    MoveSpec(
        "Hana claim_assigned", 19,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_adoption_and_renewal_keep_the_boot_generation",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The adoption return ends the entry point."),
    ),
    MoveSpec(
        "Hana read_assigned_adoption", 1,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_assigned_adoption_reads_only_the_repository_claim_paths",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "    if destination.host != transport.host or not isinstance(scope, claim_state.RepositoryScope):\n" +
            "        return HanaClaimRefused('adoption evidence is stale: the configured Hana destination differs')\n" +
            "    try:\n" +
            "        path = mac_test.claim_path(claim_state.state_paths(destination.target), scope)\n" +
            "        record = claim_state.read_run(path)\n" +
            "        if isinstance(record, claim_state.NoRun):\n" +
            "            record = claim_state.read_run(path.with_name(f'{path.stem}.slot-1.json'))\n",
            "    try:\n" +
            "        paths = claim_state.state_paths(destination.target)\n" +
            "        if destination.host != transport.host or not isinstance(scope, claim_state.RepositoryScope):\n" +
            "            return HanaClaimRefused('adoption evidence is stale: the configured Hana destination differs')\n" +
            "        path = mac_test.claim_path(paths, scope)\n" +
            "        record = claim_state.read_run(path)\n" +
            "        if isinstance(record, claim_state.NoRun):\n" +
            "            record = claim_state.read_run(path.with_name(f'{path.stem}.slot-1.json'))\n",
        ),
    ),
    MoveSpec(
        "Hana read_assigned_adoption", 2,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_assigned_adoption_reads_only_the_repository_claim_paths",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The missing-claim exit needs both claim reads."),
    ),
    MoveSpec(
        "Hana read_assigned_adoption", 3,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_assigned_adoption_reads_only_the_repository_claim_paths",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "        if isinstance(record, claim_state.NoRun):\n" +
            "            return HanaClaimRefused('adoption evidence is unavailable: the Hana claim record is missing')\n" +
            "        controller = controller_for(transport, read_only=True)\n" +
            "        snapshot = controller.read_saved_lifecycle()\n",
            "        controller = controller_for(transport, read_only=True)\n" +
            "        snapshot = controller.read_saved_lifecycle()\n" +
            "        if isinstance(record, claim_state.NoRun):\n" +
            "            return HanaClaimRefused('adoption evidence is unavailable: the Hana claim record is missing')\n",
        ),
    ),
    MoveSpec(
        "Hana read_assigned_adoption", 4,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_assigned_adoption_reads_only_the_repository_claim_paths",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "        controller = controller_for(transport, read_only=True)\n" +
            "        snapshot = controller.read_saved_lifecycle()\n" +
            "    except (OSError, ValueError, KeyError, TypeError) as error:\n" +
            "        return HanaClaimRefused(f'adoption evidence is unavailable: {error}')\n" +
            "    if isinstance(snapshot, HanaUnprovisioned):\n" +
            "        return HanaClaimRefused('adoption evidence is unavailable: the Hana lifecycle row is missing')\n" +
            "    if (record['claim_id'] != reference.claim_id or record['episode'] != reference.episode\n" +
            "            or record['attempt'] != reference.attempt or record.get('repo_name') != scope.name\n" +
            "            or record.get('repo_key') != scope.key\n" +
            "            or record['pid'] != holder.pid or record['proc_start'] != holder.start_time\n" +
            "            or record['submitting_session'] != claim_state.session_id(assignment.session)\n" +
            "            or record.get('remote_host') != destination.host or record.get('cleanup_pending')):\n",
            "        claim_differs = (record['claim_id'] != reference.claim_id or record['episode'] != reference.episode\n" +
            "            or record['attempt'] != reference.attempt or record.get('repo_name') != scope.name\n" +
            "            or record.get('repo_key') != scope.key\n" +
            "            or record['pid'] != holder.pid or record['proc_start'] != holder.start_time\n" +
            "            or record['submitting_session'] != claim_state.session_id(assignment.session)\n" +
            "            or record.get('remote_host') != destination.host or record.get('cleanup_pending'))\n" +
            "        controller = controller_for(transport, read_only=True)\n" +
            "        snapshot = controller.read_saved_lifecycle()\n" +
            "    except (OSError, ValueError, KeyError, TypeError) as error:\n" +
            "        return HanaClaimRefused(f'adoption evidence is unavailable: {error}')\n" +
            "    if isinstance(snapshot, HanaUnprovisioned):\n" +
            "        return HanaClaimRefused('adoption evidence is unavailable: the Hana lifecycle row is missing')\n" +
            "    if claim_differs:\n",
        ),
    ),
    MoveSpec(
        "Hana read_assigned_adoption", 6,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_adoption_and_renewal_keep_the_boot_generation",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "    if (snapshot.state != box.Lifecycle.READY or not isinstance(snapshot.boot, box.VerifiedBoot)\n" +
            "            or not any(claim.active and claim.execution == reference.claim_id for claim in snapshot.claims)\n" +
            "            or not isinstance(snapshot.permit, box.DeliveredPermit)\n" +
            "            or snapshot.permit.execution != reference.claim_id or snapshot.permit.expires <= controller.clock()):\n" +
            "        return HanaClaimRefused('adoption evidence is stale: the Hana lifecycle has no active permit for this claim')\n" +
            "    generation = generation_text(HanaHostGeneration(snapshot.deployment.deployment,\n" +
            "        snapshot.boot.start_token, snapshot.boot.boot_id))\n" +
            "    if record.get('instance_generation') != generation:\n" +
            "        return HanaClaimRefused('adoption evidence is stale: the Hana claim belongs to a different boot')\n",
            "    generation = (generation_text(HanaHostGeneration(snapshot.deployment.deployment,\n" +
            "        snapshot.boot.start_token, snapshot.boot.boot_id)) if isinstance(snapshot.boot, box.VerifiedBoot) else '')\n" +
            "    if (snapshot.state != box.Lifecycle.READY or not isinstance(snapshot.boot, box.VerifiedBoot)\n" +
            "            or not any(claim.active and claim.execution == reference.claim_id for claim in snapshot.claims)\n" +
            "            or not isinstance(snapshot.permit, box.DeliveredPermit)\n" +
            "            or snapshot.permit.execution != reference.claim_id or snapshot.permit.expires <= controller.clock()):\n" +
            "        return HanaClaimRefused('adoption evidence is stale: the Hana lifecycle has no active permit for this claim')\n" +
            "    if record.get('instance_generation') != generation:\n" +
            "        return HanaClaimRefused('adoption evidence is stale: the Hana claim belongs to a different boot')\n",
        ),
    ),
    MoveSpec(
        "Hana read_assigned_adoption", 7,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_adoption_and_renewal_keep_the_boot_generation",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The exact adoption or stale result ends this function."),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 1,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_returns_the_pass_or_fail_status_and_output",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "    identity = eligibility.repository_identity(repo)\n" +
            "    scope = destination.scope\n" +
            "    if (destination.target != 'hana-gpu' or destination.provider != 'ssh'\n" +
            "            or destination.slot != 1 or not isinstance(scope, claim_state.RepositoryScope)\n" +
            "            or not isinstance(identity, eligibility.KnownRepository) or scope.key != identity.key or scope.name != identity.name\n" +
            "            or not isinstance(assignment.source_key, execution_identity.SourceKeyKnown) or not command):\n" +
            "        raise ValueError('The assignment does not identify the Hana GPU step')\n" +
            "    target = target_config.configured_ssh_target(destination.target)\n" +
            "    transport = read_execution_transport(target)\n",
            "    target = target_config.configured_ssh_target(destination.target)\n" +
            "    transport = read_execution_transport(target)\n" +
            "    identity = eligibility.repository_identity(repo)\n" +
            "    scope = destination.scope\n" +
            "    if (destination.target != 'hana-gpu' or destination.provider != 'ssh'\n" +
            "            or destination.slot != 1 or not isinstance(scope, claim_state.RepositoryScope)\n" +
            "            or not isinstance(identity, eligibility.KnownRepository) or scope.key != identity.key or scope.name != identity.name\n" +
            "            or not isinstance(assignment.source_key, execution_identity.SourceKeyKnown) or not command):\n" +
            "        raise ValueError('The assignment does not identify the Hana GPU step')\n",
        ),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 2,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_returns_the_pass_or_fail_status_and_output",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "    target = target_config.configured_ssh_target(destination.target)\n" +
            "    transport = read_execution_transport(target)\n" +
            "    if not isinstance(transport, HanaGpuNextestTransport) or transport.host != destination.host:\n" +
            "        raise ValueError('The assigned target does not use the Hana GPU transport')\n" +
            "\n" +
            "    reference = placement.assigned_claim_reference(assignment)\n" +
            "    claim_id = reference.claim_id\n" +
            "    paths = claim_state.state_paths(target.name)\n",
            "    paths = claim_state.state_paths(destination.target)\n" +
            "    target = target_config.configured_ssh_target(destination.target)\n" +
            "    transport = read_execution_transport(target)\n" +
            "    if not isinstance(transport, HanaGpuNextestTransport) or transport.host != destination.host:\n" +
            "        raise ValueError('The assigned target does not use the Hana GPU transport')\n" +
            "\n" +
            "    reference = placement.assigned_claim_reference(assignment)\n" +
            "    claim_id = reference.claim_id\n",
        ),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 3,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_returns_the_pass_or_fail_status_and_output",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "    pid = os.getpid()\n" +
            "    process = process_start.process_start(pid)\n" +
            "    if not isinstance(process, process_start.Started):\n" +
            "        raise ValueError('The Hana GPU claim holder is unavailable')\n" +
            "    holder = placement.ClaimHolderIdentity(store.host_name(), pid, process.start)\n" +
            "    record: claim_state.RemoteJobClaim = {\n" +
            "        'claim_id': claim_id, 'episode': assignment.episode, 'attempt': assignment.attempt,\n" +
            "        'submitting_session': claim_state.session_id(assignment.session), 'pid': holder.pid,\n" +
            "        'proc_start': holder.start_time, 'what': 'Hana GPU nextest', 'worktree': str(repo),\n" +
            "        'since': datetime.now(UTC).isoformat(), 'repo_name': scope.name, 'repo_key': scope.key,\n" +
            "        'slot': 1, 'remote_host': transport.host, 'instance_generation': gpu_command_generation(command),\n" +
            "    }\n" +
            "\n" +
            "    def check_step() -> tuple[str, ...]:\n" +
            "        policy = gpu_step(transport, identity.key, package, 'test', command)\n" +
            "        if isinstance(policy, placement.FixedExclusion):\n" +
            "            raise ValueError(policy.reason)\n" +
            "        setup = gpu_setup(transport)\n" +
            "        if isinstance(setup, HanaStepRefused):\n" +
            "            raise ValueError(setup.reason)\n" +
            "        if not isinstance(mac_test.blocking_claim_block(paths, assignment.session), mac_test.NoMacBlock):\n" +
            "            raise ValueError('The Hana GPU target is held')\n" +
            "        return setup\n" +
            "\n" +
            "    def before_service() -> None:\n" +
            "        with claim_state.locked(paths.lock):\n" +
            "            _ = check_step()\n" +
            "            current = claim_state.read_run(path)\n" +
            "            if isinstance(current, claim_state.NoRun) or current != record:\n" +
            "                raise ValueError('The assigned Hana GPU claim changed')\n" +
            "\n" +
            "    result: gpu_size_trial.HanaGpuNextestResult | HanaStepRefused\n" +
            "    claimed = False\n" +
            "    source_changed = False\n" +
            "    try:\n" +
            "        sizes = check_step()\n",
            "    try:\n" +
            "        first_policy = gpu_step(transport, identity.key, package, 'test', command)\n" +
            "    except (OSError, ValueError, KeyError) as error:\n" +
            "        first_policy = placement.FixedExclusion(str(error))\n" +
            "    pid = os.getpid()\n" +
            "    process = process_start.process_start(pid)\n" +
            "    if not isinstance(process, process_start.Started):\n" +
            "        raise ValueError('The Hana GPU claim holder is unavailable')\n" +
            "    holder = placement.ClaimHolderIdentity(store.host_name(), pid, process.start)\n" +
            "    record: claim_state.RemoteJobClaim = {\n" +
            "        'claim_id': claim_id, 'episode': assignment.episode, 'attempt': assignment.attempt,\n" +
            "        'submitting_session': claim_state.session_id(assignment.session), 'pid': holder.pid,\n" +
            "        'proc_start': holder.start_time, 'what': 'Hana GPU nextest', 'worktree': str(repo),\n" +
            "        'since': datetime.now(UTC).isoformat(), 'repo_name': scope.name, 'repo_key': scope.key,\n" +
            "        'slot': 1, 'remote_host': transport.host, 'instance_generation': gpu_command_generation(command),\n" +
            "    }\n" +
            "\n" +
            "    def check_step(policy: placement.AllowedHost | placement.FixedExclusion | None = None) -> tuple[str, ...]:\n" +
            "        if policy is None:\n" +
            "            policy = gpu_step(transport, identity.key, package, 'test', command)\n" +
            "        if isinstance(policy, placement.FixedExclusion):\n" +
            "            raise ValueError(policy.reason)\n" +
            "        setup = gpu_setup(transport)\n" +
            "        if isinstance(setup, HanaStepRefused):\n" +
            "            raise ValueError(setup.reason)\n" +
            "        if not isinstance(mac_test.blocking_claim_block(paths, assignment.session), mac_test.NoMacBlock):\n" +
            "            raise ValueError('The Hana GPU target is held')\n" +
            "        return setup\n" +
            "\n" +
            "    def before_service() -> None:\n" +
            "        with claim_state.locked(paths.lock):\n" +
            "            _ = check_step()\n" +
            "            current = claim_state.read_run(path)\n" +
            "            if isinstance(current, claim_state.NoRun) or current != record:\n" +
            "                raise ValueError('The assigned Hana GPU claim changed')\n" +
            "\n" +
            "    result: gpu_size_trial.HanaGpuNextestResult | HanaStepRefused\n" +
            "    claimed = False\n" +
            "    source_changed = False\n" +
            "    try:\n" +
            "        sizes = check_step(first_policy)\n",
        ),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 4,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_returns_the_pass_or_fail_status_and_output",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "        policy = gpu_step(transport, identity.key, package, 'test', command)\n" +
            "        if isinstance(policy, placement.FixedExclusion):\n" +
            "            raise ValueError(policy.reason)\n" +
            "        setup = gpu_setup(transport)\n",
            "        setup_error: Exception | None = None\n" +
            "        try:\n" +
            "            setup = gpu_setup(transport)\n" +
            "        except (OSError, ValueError, KeyError) as error:\n" +
            "            setup_error = error\n" +
            "        policy = gpu_step(transport, identity.key, package, 'test', command)\n" +
            "        if isinstance(policy, placement.FixedExclusion):\n" +
            "            raise ValueError(policy.reason)\n" +
            "        if setup_error is not None:\n" +
            "            raise setup_error\n",
        ),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 5,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_returns_the_pass_or_fail_status_and_output",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "        setup = gpu_setup(transport)\n" +
            "        if isinstance(setup, HanaStepRefused):\n" +
            "            raise ValueError(setup.reason)\n" +
            "        if not isinstance(mac_test.blocking_claim_block(paths, assignment.session), mac_test.NoMacBlock):\n" +
            "            raise ValueError('The Hana GPU target is held')\n",
            "        block_error: Exception | None = None\n" +
            "        try:\n" +
            "            blocked = not isinstance(mac_test.blocking_claim_block(paths, assignment.session), mac_test.NoMacBlock)\n" +
            "        except (OSError, ValueError) as error:\n" +
            "            block_error = error\n" +
            "        setup = gpu_setup(transport)\n" +
            "        if isinstance(setup, HanaStepRefused):\n" +
            "            raise ValueError(setup.reason)\n" +
            "        if block_error is not None:\n" +
            "            raise block_error\n" +
            "        if blocked:\n" +
            "            raise ValueError('The Hana GPU target is held')\n",
        ),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 6,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_returns_the_pass_or_fail_status_and_output",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "    def check_step() -> tuple[str, ...]:\n" +
            "        policy = gpu_step(transport, identity.key, package, 'test', command)\n" +
            "        if isinstance(policy, placement.FixedExclusion):\n" +
            "            raise ValueError(policy.reason)\n" +
            "        setup = gpu_setup(transport)\n" +
            "        if isinstance(setup, HanaStepRefused):\n" +
            "            raise ValueError(setup.reason)\n" +
            "        if not isinstance(mac_test.blocking_claim_block(paths, assignment.session), mac_test.NoMacBlock):\n" +
            "            raise ValueError('The Hana GPU target is held')\n" +
            "        return setup\n" +
            "\n" +
            "    def before_service() -> None:\n" +
            "        with claim_state.locked(paths.lock):\n" +
            "            _ = check_step()\n" +
            "            current = claim_state.read_run(path)\n" +
            "            if isinstance(current, claim_state.NoRun) or current != record:\n" +
            "                raise ValueError('The assigned Hana GPU claim changed')\n" +
            "\n" +
            "    result: gpu_size_trial.HanaGpuNextestResult | HanaStepRefused\n" +
            "    claimed = False\n" +
            "    source_changed = False\n" +
            "    try:\n" +
            "        sizes = check_step()\n" +
            "        if treekey.tree_key(str(repo)) != assignment.source_key.key:\n",
            "    def check_step(*, before_block: Callable[[], None] | None = None) -> tuple[str, ...]:\n" +
            "        policy = gpu_step(transport, identity.key, package, 'test', command)\n" +
            "        if isinstance(policy, placement.FixedExclusion):\n" +
            "            raise ValueError(policy.reason)\n" +
            "        setup = gpu_setup(transport)\n" +
            "        if isinstance(setup, HanaStepRefused):\n" +
            "            raise ValueError(setup.reason)\n" +
            "        if before_block is not None:\n" +
            "            before_block()\n" +
            "        if not isinstance(mac_test.blocking_claim_block(paths, assignment.session), mac_test.NoMacBlock):\n" +
            "            raise ValueError('The Hana GPU target is held')\n" +
            "        return setup\n" +
            "\n" +
            "    def before_service() -> None:\n" +
            "        with claim_state.locked(paths.lock):\n" +
            "            _ = check_step()\n" +
            "            current = claim_state.read_run(path)\n" +
            "            if isinstance(current, claim_state.NoRun) or current != record:\n" +
            "                raise ValueError('The assigned Hana GPU claim changed')\n" +
            "\n" +
            "    result: gpu_size_trial.HanaGpuNextestResult | HanaStepRefused\n" +
            "    claimed = False\n" +
            "    source_changed = False\n" +
            "    source_key: str | None = None\n" +
            "    source_error: Exception | None = None\n" +
            "\n" +
            "    def read_before_block() -> None:\n" +
            "        nonlocal source_key, source_error\n" +
            "        try:\n" +
            "            source_key = treekey.tree_key(str(repo))\n" +
            "        except (OSError, ValueError, KeyError, subprocess.SubprocessError, copies.CopyError) as error:\n" +
            "            source_error = error\n" +
            "\n" +
            "    try:\n" +
            "        sizes = check_step(before_block=read_before_block)\n" +
            "        if source_error is not None:\n" +
            "            raise source_error\n" +
            "        if source_key != assignment.source_key.key:\n",
        ),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 10,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_returns_the_pass_or_fail_status_and_output",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "        with claim_state.locked(paths.lock):\n" +
            "            if claim_state.read_claims(paths):\n" +
            "                raise ValueError('The Hana GPU slot is busy')\n" +
            "            write_text_atomic(path, json.dumps(record) + '\\n')\n" +
            "            claimed = True\n",
            "        claims = claim_state.read_claims(paths)\n" +
            "        with claim_state.locked(paths.lock):\n" +
            "            if claims:\n" +
            "                raise ValueError('The Hana GPU slot is busy')\n" +
            "            write_text_atomic(path, json.dumps(record) + '\\n')\n" +
            "            claimed = True\n",
        ),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 11,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_returns_the_pass_or_fail_status_and_output",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The claim write needs the empty-slot result. Writing first can overwrite the claim that requires a busy refusal."),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 12,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_returns_the_pass_or_fail_status_and_output",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "        with claim_state.locked(paths.lock):\n" +
            "            if claim_state.read_claims(paths):\n" +
            "                raise ValueError('The Hana GPU slot is busy')\n" +
            "            write_text_atomic(path, json.dumps(record) + '\\n')\n" +
            "            claimed = True\n" +
            "        deadline = time.monotonic() + conf.read(transport.settings).number('api_timeout_s')\n",
            "        deadline = time.monotonic() + conf.read(transport.settings).number('api_timeout_s')\n" +
            "        with claim_state.locked(paths.lock):\n" +
            "            if claim_state.read_claims(paths):\n" +
            "                raise ValueError('The Hana GPU slot is busy')\n" +
            "            write_text_atomic(path, json.dumps(record) + '\\n')\n" +
            "            claimed = True\n",
        ),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 13,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_returns_the_pass_or_fail_status_and_output",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "        deadline = time.monotonic() + conf.read(transport.settings).number('api_timeout_s')\n" +
            "        consume = wire.ConsumePermission(admission_client.request_id(), assignment, reference, holder)\n" +
            "        permission = admission_client.consume_permission(consume)\n",
            "        consume = wire.ConsumePermission(admission_client.request_id(), assignment, reference, holder)\n" +
            "        permission = admission_client.consume_permission(consume)\n" +
            "        deadline = time.monotonic() + conf.read(transport.settings).number('api_timeout_s')\n",
        ),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 14,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_returns_the_pass_or_fail_status_and_output",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "        consume = wire.ConsumePermission(admission_client.request_id(), assignment, reference, holder)\n" +
            "        permission = admission_client.consume_permission(consume)\n" +
            "        while (isinstance(permission, wire.DispatchStatus)\n" +
            "                and isinstance(permission.permission, placement.PermissionAvailable)\n" +
            "                and permission.reason in ('adoption evidence is unavailable or stale', 'the exact claim is not adopted',\n" +
            "                    'claim holder is not a live coordinator descendant')\n" +
            "                and time.monotonic() < deadline):\n" +
            "            time.sleep(0.25)\n" +
            "            permission = admission_client.consume_permission(consume)\n" +
            "        if not isinstance(permission, wire.FirstAuthorization):\n" +
            "            raise ValueError('The queue did not authorize the Hana GPU step')\n" +
            "        result = gpu_size_trial.run_nextest(repo, commit, gpu_size_trial.HanaGpuNextestRequest(command[3:], sizes),\n" +
            "            launch=gpu_size_trial.AssignedHanaGpuLaunch(claim_id, before_service))\n",
            "        result = gpu_size_trial.run_nextest(repo, commit, gpu_size_trial.HanaGpuNextestRequest(command[3:], sizes),\n" +
            "            launch=gpu_size_trial.AssignedHanaGpuLaunch(claim_id, before_service))\n" +
            "        consume = wire.ConsumePermission(admission_client.request_id(), assignment, reference, holder)\n" +
            "        permission = admission_client.consume_permission(consume)\n" +
            "        while (isinstance(permission, wire.DispatchStatus)\n" +
            "                and isinstance(permission.permission, placement.PermissionAvailable)\n" +
            "                and permission.reason in ('adoption evidence is unavailable or stale', 'the exact claim is not adopted',\n" +
            "                    'claim holder is not a live coordinator descendant')\n" +
            "                and time.monotonic() < deadline):\n" +
            "            time.sleep(0.25)\n" +
            "            permission = admission_client.consume_permission(consume)\n" +
            "        if not isinstance(permission, wire.FirstAuthorization):\n" +
            "            raise ValueError('The queue did not authorize the Hana GPU step')\n",
        ),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 15,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_returns_the_pass_or_fail_status_and_output",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "        result = gpu_size_trial.run_nextest(repo, commit, gpu_size_trial.HanaGpuNextestRequest(command[3:], sizes),\n" +
            "            launch=gpu_size_trial.AssignedHanaGpuLaunch(claim_id, before_service))\n",
            "        before_service()\n" +
            "        result = gpu_size_trial.run_nextest(repo, commit, gpu_size_trial.HanaGpuNextestRequest(command[3:], sizes),\n" +
            "            launch=gpu_size_trial.AssignedHanaGpuLaunch(claim_id, lambda: None))\n",
        ),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 16,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_returns_the_pass_or_fail_status_and_output",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "        with claim_state.locked(paths.lock):\n" +
            "            _ = check_step()\n" +
            "            current = claim_state.read_run(path)\n" +
            "            if isinstance(current, claim_state.NoRun) or current != record:\n" +
            "                raise ValueError('The assigned Hana GPU claim changed')\n",
            "        _ = check_step()\n" +
            "        with claim_state.locked(paths.lock):\n" +
            "            current = claim_state.read_run(path)\n" +
            "            if isinstance(current, claim_state.NoRun) or current != record:\n" +
            "                raise ValueError('The assigned Hana GPU claim changed')\n",
        ),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 17,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_returns_the_pass_or_fail_status_and_output",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The refusal handler needs an exception from the claim check."),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 18,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_reports_infrastructure_refusal_after_cleanup",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "    try:\n" +
            "        sizes = check_step()\n" +
            "        if treekey.tree_key(str(repo)) != assignment.source_key.key:\n" +
            "            source_changed = True\n" +
            "            raise ValueError('The caller source changed before capture')\n" +
            "        commit = copies.capture_source(repo)\n" +
            "        if treekey.tree_key(str(repo)) != assignment.source_key.key:\n" +
            "            source_changed = True\n" +
            "            raise ValueError('The caller source changed during capture')\n" +
            "        with claim_state.locked(paths.lock):\n" +
            "            if claim_state.read_claims(paths):\n" +
            "                raise ValueError('The Hana GPU slot is busy')\n" +
            "            write_text_atomic(path, json.dumps(record) + '\\n')\n" +
            "            claimed = True\n" +
            "        deadline = time.monotonic() + conf.read(transport.settings).number('api_timeout_s')\n" +
            "        consume = wire.ConsumePermission(admission_client.request_id(), assignment, reference, holder)\n" +
            "        permission = admission_client.consume_permission(consume)\n" +
            "        while (isinstance(permission, wire.DispatchStatus)\n" +
            "                and isinstance(permission.permission, placement.PermissionAvailable)\n" +
            "                and permission.reason in ('adoption evidence is unavailable or stale', 'the exact claim is not adopted',\n" +
            "                    'claim holder is not a live coordinator descendant')\n" +
            "                and time.monotonic() < deadline):\n" +
            "            time.sleep(0.25)\n" +
            "            permission = admission_client.consume_permission(consume)\n" +
            "        if not isinstance(permission, wire.FirstAuthorization):\n" +
            "            raise ValueError('The queue did not authorize the Hana GPU step')\n" +
            "        result = gpu_size_trial.run_nextest(repo, commit, gpu_size_trial.HanaGpuNextestRequest(command[3:], sizes),\n" +
            "            launch=gpu_size_trial.AssignedHanaGpuLaunch(claim_id, before_service))\n" +
            "    except (OSError, ValueError, KeyError, wire.AdmissionUnavailable, subprocess.SubprocessError, copies.CopyError,\n" +
            "            GateRefused) as error:\n" +
            "        source_changed |= isinstance(error, copies.PreparationError) and str(error).startswith('SourceChanged:')\n" +
            "        result = HanaStepRefused(str(error))\n" +
            "    service_started = False\n" +
            "    settled = not claimed\n" +
            "    if claimed:\n" +
            "        # Keep the assignment pending if the exact claim cannot be read or released.\n" +
            "        service_started = True\n" +
            "        try:\n" +
            "            with claim_state.locked(paths.lock):\n" +
            "                current = claim_state.read_run(path)\n" +
            "                service_started = current != record\n" +
            "                if current == record or (current == dict(record, cleanup_pending=True)\n" +
            "                        and gpu_size_trial.assigned_gpu_cleanup_confirmed(claim_id)):\n" +
            "                    path.unlink()\n" +
            "                    settled = True\n" +
            "        except (OSError, claim_state.StateReadError):\n" +
            "            pass\n",
            "    failure: Exception | None = None\n" +
            "    try:\n" +
            "        sizes = check_step()\n" +
            "        if treekey.tree_key(str(repo)) != assignment.source_key.key:\n" +
            "            source_changed = True\n" +
            "            raise ValueError('The caller source changed before capture')\n" +
            "        commit = copies.capture_source(repo)\n" +
            "        if treekey.tree_key(str(repo)) != assignment.source_key.key:\n" +
            "            source_changed = True\n" +
            "            raise ValueError('The caller source changed during capture')\n" +
            "        with claim_state.locked(paths.lock):\n" +
            "            if claim_state.read_claims(paths):\n" +
            "                raise ValueError('The Hana GPU slot is busy')\n" +
            "            write_text_atomic(path, json.dumps(record) + '\\n')\n" +
            "            claimed = True\n" +
            "        deadline = time.monotonic() + conf.read(transport.settings).number('api_timeout_s')\n" +
            "        consume = wire.ConsumePermission(admission_client.request_id(), assignment, reference, holder)\n" +
            "        permission = admission_client.consume_permission(consume)\n" +
            "        while (isinstance(permission, wire.DispatchStatus)\n" +
            "                and isinstance(permission.permission, placement.PermissionAvailable)\n" +
            "                and permission.reason in ('adoption evidence is unavailable or stale', 'the exact claim is not adopted',\n" +
            "                    'claim holder is not a live coordinator descendant')\n" +
            "                and time.monotonic() < deadline):\n" +
            "            time.sleep(0.25)\n" +
            "            permission = admission_client.consume_permission(consume)\n" +
            "        if not isinstance(permission, wire.FirstAuthorization):\n" +
            "            raise ValueError('The queue did not authorize the Hana GPU step')\n" +
            "        result = gpu_size_trial.run_nextest(repo, commit, gpu_size_trial.HanaGpuNextestRequest(command[3:], sizes),\n" +
            "            launch=gpu_size_trial.AssignedHanaGpuLaunch(claim_id, before_service))\n" +
            "    except (OSError, ValueError, KeyError, wire.AdmissionUnavailable, subprocess.SubprocessError, copies.CopyError,\n" +
            "            GateRefused) as error:\n" +
            "        failure = error\n" +
            "    service_started = False\n" +
            "    settled = not claimed\n" +
            "    if claimed:\n" +
            "        # Keep the assignment pending if the exact claim cannot be read or released.\n" +
            "        service_started = True\n" +
            "        try:\n" +
            "            with claim_state.locked(paths.lock):\n" +
            "                current = claim_state.read_run(path)\n" +
            "                service_started = current != record\n" +
            "                if current == record or (current == dict(record, cleanup_pending=True)\n" +
            "                        and gpu_size_trial.assigned_gpu_cleanup_confirmed(claim_id)):\n" +
            "                    path.unlink()\n" +
            "                    settled = True\n" +
            "        except (OSError, claim_state.StateReadError):\n" +
            "            pass\n" +
            "    if failure is not None:\n" +
            "        source_changed |= isinstance(failure, copies.PreparationError) and str(failure).startswith('SourceChanged:')\n" +
            "        result = HanaStepRefused(str(failure))\n",
        ),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 19,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_retains_capacity_when_cleanup_has_no_confirmation",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "            with claim_state.locked(paths.lock):\n" +
            "                current = claim_state.read_run(path)\n" +
            "                service_started = current != record\n" +
            "                if current == record or (current == dict(record, cleanup_pending=True)\n" +
            "                        and gpu_size_trial.assigned_gpu_cleanup_confirmed(claim_id)):\n",
            "            current = claim_state.read_run(path)\n" +
            "            with claim_state.locked(paths.lock):\n" +
            "                service_started = current != record\n" +
            "                if current == record or (current == dict(record, cleanup_pending=True)\n" +
            "                        and gpu_size_trial.assigned_gpu_cleanup_confirmed(claim_id)):\n",
        ),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 20,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_retains_capacity_when_cleanup_has_no_confirmation",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The exact claim and cleanup result select the file to delete. Deleting first can remove a different claim."),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 21,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_pending_claim_release_preserves_the_test_verdict_and_output",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The refusal evidence uses the final release result to select settled or pending."),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 22,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_reports_infrastructure_refusal_after_cleanup",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The completion result file belongs to the successful trial branch."),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 23,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_returns_the_pass_or_fail_status_and_output",
        "scripts/aws_target/hana_placement_adapter.py",
        Replacement(
            "        print(result.stdout, end='', flush=True)\n" +
            "        print(result.stderr, end='', file=sys.stderr, flush=True)\n" +
            "        word = 'passed' if result.exit_code == 0 else 'failed'\n" +
            "        write_text_atomic(result_file, f'outcome={word}\\nseconds={time.monotonic() - started:.3f}\\n')\n" +
            "        report = wire.ExecutionReport(admission_client.request_id(), assignment, reference,\n" +
            "            execution_identity.ExecutionEvidenceUnavailable('The GPU box has terminated', time.time()),\n" +
            "            placement.AttemptCompleted(result.exit_code), dispatch)\n" +
            "        status = result.exit_code\n" +
            "    try:\n" +
            "        response = admission_client.report_execution(report)\n" +
            "        if response.assignment != assignment or (settled and isinstance(report.outcome, placement.AttemptCompleted)\n" +
            "                and response.state != placement.ClosedAssignment('completed')):\n" +
            "            raise wire.AdmissionUnavailable('The queue did not confirm the Hana GPU result')\n" +
            "    except (OSError, wire.AdmissionUnavailable) as error:\n" +
            "        print('Hana GPU queue report failed: ' + str(error), file=sys.stderr)\n",
            "        word = 'passed' if result.exit_code == 0 else 'failed'\n" +
            "        report = wire.ExecutionReport(admission_client.request_id(), assignment, reference,\n" +
            "            execution_identity.ExecutionEvidenceUnavailable('The GPU box has terminated', time.time()),\n" +
            "            placement.AttemptCompleted(result.exit_code), dispatch)\n" +
            "        status = result.exit_code\n" +
            "    try:\n" +
            "        response = admission_client.report_execution(report)\n" +
            "        if response.assignment != assignment or (settled and isinstance(report.outcome, placement.AttemptCompleted)\n" +
            "                and response.state != placement.ClosedAssignment('completed')):\n" +
            "            raise wire.AdmissionUnavailable('The queue did not confirm the Hana GPU result')\n" +
            "    except (OSError, wire.AdmissionUnavailable) as error:\n" +
            "        print('Hana GPU queue report failed: ' + str(error), file=sys.stderr)\n" +
            "    if not isinstance(result, HanaStepRefused):\n" +
            "        print(result.stdout, end='', flush=True)\n" +
            "        print(result.stderr, end='', file=sys.stderr, flush=True)\n" +
            "        write_text_atomic(result_file, f'outcome={word}\\nseconds={time.monotonic() - started:.3f}\\n')\n",
        ),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 24,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_returns_the_pass_or_fail_status_and_output",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The queue error handler only runs when the report or confirmation fails."),
    ),
    MoveSpec(
        "GPU run_gpu_assignment", 25,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_queue_outage_preserves_the_test_verdict_and_output",
        "scripts/aws_target/hana_placement_adapter.py",
        CannotMove("The status return ends the run."),
    ),
    MoveSpec(
        "Fixed placement candidates", 1,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_fixed_candidates_preserve_order_and_use_one_slot_without_ssh",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "    repository = eligibility.repository_identity(repo_root)\n" +
            "    candidates: list[placement.PlacementCandidate] = []\n" +
            "    selected = selection.target if isinstance(selection, Pinned) and isinstance(rule, AnyTarget) else \"\"\n" +
            "    with conf.report_key_changes():\n" +
            "        for target in read_targets(selected=selected, purpose=RegistryRead.PLACEMENT):\n",
            "    candidates: list[placement.PlacementCandidate] = []\n" +
            "    selected = selection.target if isinstance(selection, Pinned) and isinstance(rule, AnyTarget) else \"\"\n" +
            "    with conf.report_key_changes():\n" +
            "        targets = read_targets(selected=selected, purpose=RegistryRead.PLACEMENT)\n" +
            "        repository = eligibility.repository_identity(repo_root)\n" +
            "        for target in targets:\n",
        ),
    ),
    MoveSpec(
        "Fixed placement candidates", 2,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_fixed_candidates_preserve_order_and_use_one_slot_without_ssh",
        "scripts/build_targets/build_targets.py",
        CannotMove("Selecting explicit per-target settings needs the registry result."),
    ),
    MoveSpec(
        "Fixed placement candidates", 4,
        "scripts.build_queue.test_placement.PlacementTests.test_gate_constraints_name_the_guest_and_natedev",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "    job = gate_job_for_command(command)\n" +
            "    if isinstance(rule, NatedevOnly):\n" +
            "        policy = placement.FixedExclusion(rule.reason)\n" +
            "    elif kind != HAND_MADE_KIND and (not isinstance(job, StepJob) or job.step not in (\n" +
            "            \"test-affected\", \"test-all\", \"test-modules\", \"test-nightly\", \"integrate\")):\n" +
            "        policy = placement.FixedExclusion(\"command\")\n" +
            "    else:\n" +
            "        try:\n" +
            "            if build_folders.repo_word(repo_root) == \"claude\":\n" +
            "                host = mac_linux.read_settings(conf.read(\"build_targets\")).ssh_hops[1]\n" +
            "                policy = placement.AllowedHost()\n" +
            "            else:\n" +
            "                policy = placement.FixedExclusion(\"repo\")\n",
            "    try:\n" +
            "        repo_word = build_folders.repo_word(repo_root)\n" +
            "    except build_folders.InvalidFolderForm:\n" +
            "        repo_word = ''\n" +
            "    job = gate_job_for_command(command)\n" +
            "    if isinstance(rule, NatedevOnly):\n" +
            "        policy = placement.FixedExclusion(rule.reason)\n" +
            "    elif kind != HAND_MADE_KIND and (not isinstance(job, StepJob) or job.step not in (\n" +
            "            \"test-affected\", \"test-all\", \"test-modules\", \"test-nightly\", \"integrate\")):\n" +
            "        policy = placement.FixedExclusion(\"command\")\n" +
            "    else:\n" +
            "        try:\n" +
            "            if repo_word == \"claude\":\n" +
            "                host = mac_linux.read_settings(conf.read(\"build_targets\")).ssh_hops[1]\n" +
            "                policy = placement.AllowedHost()\n" +
            "            else:\n" +
            "                policy = placement.FixedExclusion(\"repo\")\n",
        ),
    ),
    MoveSpec(
        "Fixed placement candidates", 5,
        "scripts.build_queue.test_placement.PlacementTests.test_gate_constraints_name_the_guest_and_natedev",
        "scripts/build_targets/build_targets.py",
        CannotMove("The guest candidate needs the host and exclusion from this read."),
    ),
    MoveSpec(
        "Fixed placement candidates", 6,
        "scripts.build_queue.test_placement.PlacementTests.test_gate_constraints_name_the_guest_and_natedev",
        "scripts/build_targets/build_targets.py",
        CannotMove("The ordinary target settings belong to the non-guest branch."),
    ),
    MoveSpec(
        "Fixed placement candidates", 7,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_fixed_candidates_preserve_order_and_use_one_slot_without_ssh",
        "scripts/build_targets/build_targets.py",
        CannotMove("The transport decides whether the GPU exclusions apply."),
    ),
    MoveSpec(
        "Fixed placement candidates", 8,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_admits_only_the_pinned_configured_test_in_one_slot",
        "scripts/build_targets/build_targets.py",
        CannotMove("Hana control policy belongs to a different transport branch."),
    ),
    MoveSpec(
        "Fixed placement candidates", 9,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_disallowed_workloads_remain_excluded_when_pinned",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "            route = hana_placement_adapter.configured_route(configuration, str(repo_root), kind)\n" +
            "            if isinstance(rule, NatedevOnly):\n" +
            "                policy = placement.FixedExclusion(rule.reason)\n" +
            "            elif isinstance(route, hana_placement.HanaStepRefused):\n" +
            "                policy = placement.FixedExclusion(route.reason)\n" +
            "            elif command:\n" +
            "                judgment = hana_placement.classify_command('check' if kind == 'check' else 'clippy', kind, command)\n" +
            "                if isinstance(judgment, hana_placement.HanaStepRefused):\n" +
            "                    policy = placement.FixedExclusion('command')\n",
            "            judgment = (hana_placement.classify_command('check' if kind == 'check' else 'clippy', kind, command)\n" +
            "                        if command else None)\n" +
            "            route = hana_placement_adapter.configured_route(configuration, str(repo_root), kind)\n" +
            "            if isinstance(rule, NatedevOnly):\n" +
            "                policy = placement.FixedExclusion(rule.reason)\n" +
            "            elif isinstance(route, hana_placement.HanaStepRefused):\n" +
            "                policy = placement.FixedExclusion(route.reason)\n" +
            "            elif isinstance(judgment, hana_placement.HanaStepRefused):\n" +
            "                policy = placement.FixedExclusion('command')\n",
        ),
    ),
    MoveSpec(
        "Fixed placement candidates", 10,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_only_judgments_pass_original_profile_and_command_checks",
        "scripts/build_targets/build_targets.py",
        CannotMove("The ordinary SSH paths belong to a different transport branch."),
    ),
    MoveSpec(
        "Fixed placement candidates", 12,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_copy_folder_names_keep_the_repository_linux_only_policy",
        "scripts/build_targets/build_targets.py",
        Replacement(
            "        if paths.platform == \"macos\":\n" +
            "            identity = claim_state.mac_repository_identity(str(repo_root))\n" +
            "            if isinstance(identity, claim_state.MacMirrorIdentity):\n" +
            "                scope = claim_state.RepositoryScope(identity.mirror_name, identity.key)\n" +
            "                repository = eligibility.KnownRepository(identity.mirror_name, identity.key)\n" +
            "            else:\n" +
            "                scope = claim_state.WHOLE_MAC\n" +
            "                repository = eligibility.UNKNOWN_REPOSITORY\n" +
            "        else:\n" +
            "            scope = claim_state.target_claim_scope(paths, str(repo_root))\n" +
            "        host = configuration.text(\"host\")\n",
            "        host = configuration.text(\"host\")\n" +
            "        if paths.platform == \"macos\":\n" +
            "            identity = claim_state.mac_repository_identity(str(repo_root))\n" +
            "            if isinstance(identity, claim_state.MacMirrorIdentity):\n" +
            "                scope = claim_state.RepositoryScope(identity.mirror_name, identity.key)\n" +
            "                repository = eligibility.KnownRepository(identity.mirror_name, identity.key)\n" +
            "            else:\n" +
            "                scope = claim_state.WHOLE_MAC\n" +
            "                repository = eligibility.UNKNOWN_REPOSITORY\n" +
            "        else:\n" +
            "            scope = claim_state.target_claim_scope(paths, str(repo_root))\n",
        ),
    ),
    MoveSpec(
        "Fixed placement candidates", 14,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_mac_run_bypasses_repository_policy_without_cargo_manifest",
        "scripts/build_targets/build_targets.py",
        CannotMove("The unreadable return handles an exception from this policy. A successful candidate uses its result."),
    ),
    MoveSpec(
        "Fixed placement candidates", 16,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_fixed_candidates_preserve_order_and_use_one_slot_without_ssh",
        "scripts/build_targets/build_targets.py",
        CannotMove("This return completes candidate collection."),
    ),
    MoveSpec(
        "Eligibility CLI", 6,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_pinned_eligibility_repeated_in_a_wait_starts_no_recovery",
        "scripts/build_targets/build_targets.py",
        CannotMove("The pinned eligibility result and error need the selected SSH target."),
    ),
    MoveSpec(
        "Eligibility CLI", 7,
        "scripts.mac_test.test_failed_probe_mark.FailedProbeTests.test_pinned_eligibility_repeated_in_a_wait_starts_no_recovery",
        "scripts/build_targets/build_targets.py",
        CannotMove("The kind-specific command is a separate CLI branch."),
    ),
    MoveSpec(
        "Eligibility CLI", 8,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_kind_table_keeps_target_order_settings_and_each_mac_decision",
        "scripts/build_targets/build_targets.py",
        CannotMove("The fallback output uses the routing or configuration error raised by this step."),
    ),
    MoveSpec(
        "Eligibility CLI", 9,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_kind_table_keeps_target_order_settings_and_each_mac_decision",
        "scripts/build_targets/build_targets.py",
        CannotMove("This output completes the command."),
    ),
    MoveSpec(
        "Basic eligibility", 1,
        "scripts.build_targets.test_targets.EligibilityTests.test_eligibility_table_keeps_linux_and_excludes_each_mac_constraint",
        "scripts/build_targets/targets.py",
        CannotMove("The all-Linux check needs the registered target platforms."),
    ),
    MoveSpec(
        "Basic eligibility", 4,
        "scripts.build_targets.test_targets.EligibilityTests.test_unknown_repository_excludes_mac_without_excluding_linux",
        "scripts/build_targets/targets.py",
        Replacement(
            "    for target in configured:\n" +
            "        if target.platform == \"linux\":\n" +
            "            results.append(EligibleTarget(target))\n" +
            "        elif isinstance(routing, LocalRequired):\n" +
            "            results.append(ExcludedTarget(target, routing.reason))\n" +
            "        elif isinstance(repository, eligibility.UnknownRepository):\n" +
            "            results.append(ExcludedTarget(target, \"repo\"))\n" +
            "        else:\n" +
            "            config = eligibility.read_target_settings(target.settings) if isinstance(target, SshTarget) else eligibility.read_target_settings()\n" +
            "            policy = eligibility.linux_only_policy(config, repository, repo_root, package, kind=\"\")\n" +
            "            results.append(ExcludedTarget(target, policy.reason) if isinstance(policy, eligibility.IneligibleMacStep)\n" +
            "                           else EligibleTarget(target))\n" +
            "    return tuple(results)\n",
            "    for target in configured:\n" +
            "        if target.platform == \"linux\":\n" +
            "            results.append(EligibleTarget(target))\n" +
            "            continue\n" +
            "        config = eligibility.read_target_settings(target.settings) if isinstance(target, SshTarget) else eligibility.read_target_settings()\n" +
            "        if isinstance(routing, LocalRequired):\n" +
            "            results.append(ExcludedTarget(target, routing.reason))\n" +
            "        elif isinstance(repository, eligibility.UnknownRepository):\n" +
            "            results.append(ExcludedTarget(target, \"repo\"))\n" +
            "        else:\n" +
            "            policy = eligibility.linux_only_policy(config, repository, repo_root, package, kind=\"\")\n" +
            "            results.append(ExcludedTarget(target, policy.reason) if isinstance(policy, eligibility.IneligibleMacStep)\n" +
            "                           else EligibleTarget(target))\n" +
            "    return tuple(results)\n",
        ),
    ),
    MoveSpec(
        "Basic eligibility", 5,
        "scripts.build_targets.test_targets.EligibilityTests.test_mac_table_uses_the_offload_linux_only_rule",
        "scripts/build_targets/targets.py",
        CannotMove("The CLI needs the completed ordered result to print each target."),
    ),
    MoveSpec(
        "Target registry and settings helpers", 1,
        "scripts.build_targets.test_build_targets.FolderInvocationTests.test_verify_commands_open_each_config_once",
        "scripts/build_targets/target_config.py",
        CannotMove("The target list needs the parsed registry from this read."),
    ),
    MoveSpec(
        "Target registry and settings helpers", 6,
        "scripts.mac_test.test_target_state.TargetStateTests.test_unknown_target_commands_refuse_before_any_state_write",
        "scripts/build_targets/target_config.py",
        CannotMove("The special guest lookup belongs to its own path."),
    ),
    MoveSpec(
        "Target registry and settings helpers", 8,
        "scripts.mac_test.test_target_state.TargetStateTests.test_target_paths_keep_all_coordination_files_in_the_selected_directory",
        "scripts/mac_test/eligibility.py",
        CannotMove("The execution settings lookup is a separate entry point."),
    ),
    MoveSpec(
        "Target registry and settings helpers", 9,
        "scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_linux_only_work_keeps_linux_capacity_without_a_mac",
        "scripts/mac_test/eligibility.py",
        Replacement(
            "    config = read_target_settings(path)\n" +
            "    values = config.values()\n" +
            "    values[\"mirror_busy_backoff_s\"] = str(conf.read(\"mac_test\").number(\"mirror_busy_backoff_s\"))\n" +
            "    values[\"abandoned_session_minutes\"] = str(conf.read(\"mac_test\").whole(\"abandoned_session_minutes\"))\n" +
            "    return OffloadConfig(\n" +
            "        enabled=config.text(\"offload\") == \"on\",\n" +
            "        connection=connection_settings(config),\n",
            "    mac_defaults = conf.read(\"mac_test\")\n" +
            "    mirror_backoff = mac_defaults.number(\"mirror_busy_backoff_s\")\n" +
            "    abandoned_minutes = conf.read(\"mac_test\").whole(\"abandoned_session_minutes\")\n" +
            "    config = read_target_settings(path)\n" +
            "    values = config.values()\n" +
            "    values[\"mirror_busy_backoff_s\"] = str(mirror_backoff)\n" +
            "    values[\"abandoned_session_minutes\"] = str(abandoned_minutes)\n" +
            "    return OffloadConfig(\n" +
            "        enabled=config.text(\"offload\") == \"on\",\n" +
            "        connection=connection_settings(config),\n",
        ),
    ),
    MoveSpec(
        "Target registry and settings helpers", 10,
        "scripts.build_targets.test_ssh_eligibility.SshEligibilityTests.test_linux_only_work_keeps_linux_capacity_without_a_mac",
        "scripts/mac_test/eligibility.py",
        CannotMove("The full settings function returns here. The light probe reads belong to a different function."),
    ),
    MoveSpec(
        "Configuration reading and recovery", 1,
        "scripts.build_targets.test_build_targets.FolderInvocationTests.test_verify_commands_open_each_config_once",
        "scripts/lib/conf.py",
        CannotMove("The key lookup requires the parsed live data or the saved read error."),
    ),
    MoveSpec(
        "Configuration reading and recovery", 4,
        "scripts.lib.test_conf.ConfTests.test_missing_live_key_uses_repository_without_changing_live_values",
        "scripts/lib/conf.py",
        Replacement(
            "        if repository_allowed and self.repository_allowed and isinstance(self.file, str):\n" +
            "            repository = _repository_path(self.file)\n" +
            "            if repository != self.source:\n" +
            "                try:\n" +
            "                    value, _ = read_key(_read_settings(repository.read_text(encoding=\"utf-8\"), repository))\n" +
            "                    return RecoveredValue(value, reason)\n" +
            "                except (OSError, UnicodeError, ValueError, ArithmeticError):\n" +
            "                    pass\n" +
            "        if warn:\n" +
            "            _key_warning(self.source, key, reason, bad, self.stamp)\n",
            "        if warn:\n" +
            "            _key_warning(self.source, key, reason, bad, self.stamp)\n" +
            "        if repository_allowed and self.repository_allowed and isinstance(self.file, str):\n" +
            "            repository = _repository_path(self.file)\n" +
            "            if repository != self.source:\n" +
            "                try:\n" +
            "                    value, _ = read_key(_read_settings(repository.read_text(encoding=\"utf-8\"), repository))\n" +
            "                    return RecoveredValue(value, reason)\n" +
            "                except (OSError, UnicodeError, ValueError, ArithmeticError):\n" +
            "                    pass\n",
        ),
    ),
    MoveSpec(
        "Configuration reading and recovery", 5,
        "scripts.lib.test_conf.ConfTests.test_missing_live_key_uses_repository_without_changing_live_values",
        "scripts/lib/conf.py",
        Replacement(
            "        if repository_allowed and self.repository_allowed and isinstance(self.file, str):\n" +
            "            repository = _repository_path(self.file)\n" +
            "            if repository != self.source:\n" +
            "                try:\n" +
            "                    value, _ = read_key(_read_settings(repository.read_text(encoding=\"utf-8\"), repository))\n" +
            "                    return RecoveredValue(value, reason)\n" +
            "                except (OSError, UnicodeError, ValueError, ArithmeticError):\n" +
            "                    pass\n" +
            "        if warn:\n" +
            "            _key_warning(self.source, key, reason, bad, self.stamp)\n",
            "        if warn:\n" +
            "            _key_warning(self.source, key, reason, bad, self.stamp)\n" +
            "        if repository_allowed and self.repository_allowed and isinstance(self.file, str):\n" +
            "            repository = _repository_path(self.file)\n" +
            "            if repository != self.source:\n" +
            "                try:\n" +
            "                    value, _ = read_key(_read_settings(repository.read_text(encoding=\"utf-8\"), repository))\n" +
            "                    return RecoveredValue(value, reason)\n" +
            "                except (OSError, UnicodeError, ValueError, ArithmeticError):\n" +
            "                    pass\n",
        ),
    ),
    MoveSpec(
        "Configuration reading and recovery", 6,
        "scripts.lib.test_conf.ConfTests.test_bad_live_setting_recovers_from_history_at_use",
        "scripts/lib/conf.py",
        Replacement(
            "        if warn:\n" +
            "            _key_warning(self.source, key, reason, bad, self.stamp)\n" +
            "        current_limit = \"\"\n" +
            "        if use_file_limits and isinstance(self.settings, dict):\n" +
            "            current = self.settings.get(self.effective_key(key) if host_override is HostOverride.APPLIES else key)\n" +
            "            if current is not None and current.limit.startswith((\"# whole:\", \"# range:\", \"# one of:\")):\n" +
            "                current_limit = current.limit\n" +
            "        fallback: RecoveredValue[Result] | None = None\n" +
            "        for committed in _committed_files(self.source):\n",
            "        current_limit = \"\"\n" +
            "        if use_file_limits and isinstance(self.settings, dict):\n" +
            "            current = self.settings.get(self.effective_key(key) if host_override is HostOverride.APPLIES else key)\n" +
            "            if current is not None and current.limit.startswith((\"# whole:\", \"# range:\", \"# one of:\")):\n" +
            "                current_limit = current.limit\n" +
            "        fallback: RecoveredValue[Result] | None = None\n" +
            "        committed_sources = iter(_committed_files(self.source))\n" +
            "        first_source = next(committed_sources, None)\n" +
            "        if warn:\n" +
            "            _key_warning(self.source, key, reason, bad, self.stamp)\n" +
            "        from itertools import chain\n" +
            "\n" +
            "        for committed in chain(() if first_source is None else (first_source,), committed_sources):\n",
        ),
    ),
    MoveSpec(
        "Configuration reading and recovery", 7,
        "scripts.lib.test_conf.ConfTests.test_recovery_skips_values_outside_the_current_limits",
        "scripts/lib/conf.py",
        CannotMove("The caller uses the recovered value to select its return or Unusable."),
    ),
    MoveSpec(
        "Configuration reading and recovery", 11,
        "scripts.lib.test_conf.ConfTests.test_map_recovers_the_newest_decodable_file_after_file_damage",
        "scripts/lib/conf.py",
        Replacement(
            "        for contents in _committed_files(self.source):\n" +
            "            _warning(f\"warning: {self.source}: keys: {fault.reason}\")\n" +
            "            return _read_settings(contents, self.source)\n" +
            "        _warning(f\"warning: {self.source}: keys: {fault.reason}\")\n" +
            "        raise Unusable(f\"{self.source}: keys: {fault.reason}; no usable committed file\")\n",
            "        _warning(f\"warning: {self.source}: keys: {fault.reason}\")\n" +
            "        for contents in _committed_files(self.source):\n" +
            "            return _read_settings(contents, self.source)\n" +
            "        raise Unusable(f\"{self.source}: keys: {fault.reason}; no usable committed file\")\n",
        ),
    ),
    MoveSpec(
        "Configuration reading and recovery", 12,
        "scripts.lib.test_conf.ConfTests.test_map_refuses_when_no_committed_file_decodes",
        "scripts/lib/conf.py",
        CannotMove("The raise ends recovery. There is no later machine step."),
    ),
    MoveSpec(
        "Run identity and process helpers", 1,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_explicit_session_keeps_the_block_exemption_out_of_the_environment",
        "scripts/mac_test/claim_state.py",
        CannotMove("The staff read requires the run name from the environment. An explicit session skips both reads."),
    ),
    MoveSpec(
        "Run identity and process helpers", 2,
        "scripts.mac_test.test_mac_test.MacTestCommandTests.test_unit_worker_claim_uses_director_identity_for_block_and_record",
        "scripts/build_hold/owning_session.py",
        CannotMove("Git discovery belongs to another helper. The session lookup returns its result here."),
    ),
    MoveSpec(
        "Run identity and process helpers", 4,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_copy_folder_names_keep_the_repository_linux_only_policy",
        "scripts/buildlog/repository.py",
        Replacement(
            "        source = borrowed_git_dir(common) or _stored_local_origin_git_dir(common)\n",
            "        source = _stored_local_origin_git_dir(common) or borrowed_git_dir(common)\n",
        ),
    ),
    MoveSpec(
        "Run identity and process helpers", 7,
        "scripts.build_queue.test_mac_run.MacRunTests.test_mac_capacity_shares_global_alias_and_ssh_https_origins",
        "scripts/mac_test/claim_state.py",
        CannotMove("The relative-origin branch needs the origin text from this read."),
    ),
    MoveSpec(
        "Run identity and process helpers", 8,
        "scripts.build_queue.test_mac_run.MacRunTests.test_separate_git_directory_with_a_relative_origin_shares_capacity",
        "scripts/buildlog/repository.py",
        CannotMove("The worktree config check runs in the origin lookup. It is complete before the relative path check."),
    ),
    MoveSpec(
        "Run identity and process helpers", 9,
        "scripts.build_queue.test_mac_run.MacRunTests.test_mac_capacity_shares_global_alias_and_ssh_https_origins",
        "scripts/buildlog/repository.py",
        Replacement(
            "        # A worktree origin can activate a conditional include in another scope.\n" +
            "        result = _git_config(common, \"--local\", \"--includes\", \"--null\", \"--get-all\", \"remote.origin.url\")\n" +
            "        if result.returncode == 1:\n" +
            "            return \"\"\n" +
            "        result.check_returncode()\n" +
            "        urls.append(result.stdout.split(\"\\0\", 1)[0])\n" +
            "        fields = _mac_rewrites_without_worktree(common).split(\"\\0\")\n",
            "        rewrite_error: Exception | None = None\n" +
            "        try:\n" +
            "            fields = _mac_rewrites_without_worktree(common).split(\"\\0\")\n" +
            "        except (OSError, ValueError, subprocess.SubprocessError) as error:\n" +
            "            rewrite_error = error\n" +
            "        # A worktree origin can activate a conditional include in another scope.\n" +
            "        result = _git_config(common, \"--local\", \"--includes\", \"--null\", \"--get-all\", \"remote.origin.url\")\n" +
            "        if result.returncode == 1:\n" +
            "            return \"\"\n" +
            "        result.check_returncode()\n" +
            "        urls.append(result.stdout.split(\"\\0\", 1)[0])\n" +
            "        if rewrite_error is not None:\n" +
            "            raise rewrite_error\n",
        ),
    ),
    MoveSpec(
        "Run identity and process helpers", 10,
        "scripts.build_queue.test_mac_run.MacRunTests.test_mac_capacity_shares_global_alias_and_ssh_https_origins",
        "scripts/buildlog/repository.py",
        CannotMove("Git reads the include file that this step writes."),
    ),
    MoveSpec(
        "Run identity and process helpers", 11,
        "scripts.build_queue.test_mac_run.MacRunTests.test_mac_capacity_shares_global_alias_and_ssh_https_origins",
        "scripts/buildlog/repository.py",
        CannotMove("Git needs the temporary file to remain open until its read finishes. The other path uses a separate Git call."),
    ),
    MoveSpec(
        "Run identity and process helpers", 12,
        "scripts.build_targets.test_build_targets.StepKindEligibilityTests.test_copy_folder_names_keep_the_repository_linux_only_policy",
        "scripts/mac_test/claim_state.py",
        CannotMove("Mirror selection ends this helper. The invalid process guard belongs to another entry point."),
    ),
    MoveSpec(
        "Hana image check", 1,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_missing_image_digest_excludes_the_box_before_assignment",
        "scripts/aws_target/hana_image.py",
        CannotMove("The identity and digest checks require the decoded setup record."),
    ),
    MoveSpec(
        "Hana image check", 2,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_missing_image_digest_excludes_the_box_before_assignment",
        "scripts/aws_target/hana_image.py",
        Replacement(
            "    return (setup.get('deployment') == deployment and setup.get('instance') == instance\n" +
            "            and setup_image_is_current(setup, configuration))\n",
            "    digest = hana_render.decode_guest_digest(setup.get('guest_digest'))\n" +
            "    try:\n" +
            "        rendered = hana_render.guest_digest(configuration)\n" +
            "    except (OSError, ValueError):\n" +
            "        return False\n" +
            "    return (setup.get('deployment') == deployment and setup.get('instance') == instance\n" +
            "            and isinstance(digest, hana_render.GuestDigest) and digest == rendered)\n",
        ),
    ),
    MoveSpec(
        "Hana preview pricing helpers", 3,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_preview_does_not_cache_a_budget_recovered_from_git",
        "scripts/aws_target/ledger.py",
        Replacement(
            "            settings = read_settings(settings_path)\n" +
            "            evidence = GuardEvidence(purpose, settings.limits, evidence.costs, settings)\n" +
            "            readings = self.read_bills()\n",
            "            readings = self.read_bills()\n" +
            "            settings = read_settings(settings_path)\n" +
            "            evidence = GuardEvidence(purpose, settings.limits, evidence.costs, settings)\n",
        ),
    ),
    MoveSpec(
        "Hana preview pricing helpers", 4,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_bill_creation_and_update_refresh_the_preview",
        "scripts/aws_target/ledger.py",
        CannotMove("The cost estimate uses the charge records from this read."),
    ),
    MoveSpec(
        "Hana preview pricing helpers", 5,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_ledger_change_refreshes_an_allowed_preview",
        "scripts/aws_target/ledger.py",
        Replacement(
            "            costs = self._guard_estimate(state, settings, now, readings)\n" +
            "            evidence = GuardEvidence(purpose, settings.limits, costs, settings)\n" +
            "            if purpose != \"deployment\":\n" +
            "                _require_instance_observation(state)\n" +
            "            complete_days = self.read_complete_day_amounts(settings, now)\n",
            "            complete_days = self.read_complete_day_amounts(settings, now)\n" +
            "            costs = self._guard_estimate(state, settings, now, readings)\n" +
            "            evidence = GuardEvidence(purpose, settings.limits, costs, settings)\n" +
            "            if purpose != \"deployment\":\n" +
            "                _require_instance_observation(state)\n",
        ),
    ),
    MoveSpec(
        "Hana preview pricing helpers", 7,
        "scripts.aws_target.test_hana_placement.HanaPlacementTests.test_refusal_is_shared_until_spending_configuration_changes",
        "scripts/aws_target/ledger.py",
        CannotMove("The error exit needs an exception from this computation. A normal decision returns here."),
    ),
    MoveSpec(
        "Interrupted Mac claim replacement sweep", 5,
        "scripts.build_queue.test_mac_run.MacRunTests.test_release_wait_prevents_retry_after_a_stop_before_permission",
        "scripts/mac_test/claim_state.py",
        Replacement(
            "        try:\n" +
            "            retired.update(retire_replaced_reservation(paths, claim.path, record, allow_retry=not legacy and not pending))\n" +
            "            if legacy or pending:\n" +
            "                # Keep the claim for remote cleanup. Remote work can still run.\n" +
            "                completed = record.copy()\n" +
            "                del completed[\"replaced_reservation\"]\n" +
            "                write_text_atomic(claim.path, json.dumps(completed) + \"\\n\")\n" +
            "                current.append(HeldClaim(claim.scope, claim.path, completed))\n" +
            "                continue\n" +
            "            claim.path.unlink(missing_ok=True)\n" +
            "            retired.add(claim.path)\n",
            "        try:\n" +
            "            if legacy or pending:\n" +
            "                completed = record.copy()\n" +
            "                del completed[\"replaced_reservation\"]\n" +
            "                write_text_atomic(claim.path, json.dumps(completed) + \"\\n\")\n" +
            "                retired.update(retire_replaced_reservation(paths, claim.path, record, allow_retry=not legacy and not pending))\n" +
            "                current.append(HeldClaim(claim.scope, claim.path, completed))\n" +
            "                continue\n" +
            "            claim.path.unlink(missing_ok=True)\n" +
            "            retired.update(retire_replaced_reservation(paths, claim.path, record, allow_retry=not legacy and not pending))\n" +
            "            retired.add(claim.path)\n",
        ),
    ),
    MoveSpec(
        "Interrupted Mac claim replacement sweep", 7,
        "scripts.build_queue.test_mac_run.MacRunTests.test_sweep_removes_a_retry_proof_when_the_waiter_ends",
        "scripts/mac_test/claim_state.py",
        CannotMove("The retry deletion needs the exact record and its ended-owner evidence."),
    ),
    MoveSpec(
        "Interrupted Mac claim replacement sweep", 8,
        "scripts.build_queue.test_mac_run.MacRunTests.test_sweep_removes_a_retry_proof_when_the_waiter_ends",
        "scripts/mac_test/claim_state.py",
        CannotMove("The retry sweep is the last machine step before returning the current claims."),
    ),
    MoveSpec(
        "Atomic publication helper", 1,
        "scripts.lib.test_atomic_file.AtomicFileTests.test_write_creates_a_missing_parent_folder",
        "scripts/lib/atomic_file.py",
        Replacement(
            "    remove_dead_temporary_files(path)\n" +
            "    descriptor, name = tempfile.mkstemp(prefix=f\".{path.name}.{os.getpid()}.\", suffix=\".tmp\", dir=path.parent)\n" +
            "    temporary = Path(name)\n" +
            "    try:\n" +
            "        with cast(TextIO | BinaryIO, os.fdopen(\n" +
            "                descriptor, \"w\" if isinstance(content, str) else \"wb\",\n" +
            "                encoding=\"utf-8\" if isinstance(content, str) else None)) as stream:\n" +
            "            os.fchmod(stream.fileno(), mode)\n" +
            "            if isinstance(content, str):\n" +
            "                _ = cast(TextIO, stream).write(content)\n" +
            "            else:\n" +
            "                _ = cast(BinaryIO, stream).write(content)\n" +
            "            stream.flush()\n" +
            "            os.fsync(stream.fileno())\n" +
            "        yield temporary\n",
            "    descriptor, name = tempfile.mkstemp(prefix=f\".{path.name}.{os.getpid()}.\", suffix=\".tmp\", dir=path.parent)\n" +
            "    temporary = Path(name)\n" +
            "    try:\n" +
            "        with cast(TextIO | BinaryIO, os.fdopen(\n" +
            "                descriptor, \"w\" if isinstance(content, str) else \"wb\",\n" +
            "                encoding=\"utf-8\" if isinstance(content, str) else None)) as stream:\n" +
            "            os.fchmod(stream.fileno(), mode)\n" +
            "            if isinstance(content, str):\n" +
            "                _ = cast(TextIO, stream).write(content)\n" +
            "            else:\n" +
            "                _ = cast(BinaryIO, stream).write(content)\n" +
            "            stream.flush()\n" +
            "            os.fsync(stream.fileno())\n" +
            "        remove_dead_temporary_files(path)\n" +
            "        yield temporary\n",
        ),
    ),
    MoveSpec(
        "Atomic publication helper", 2,
        "scripts.lib.test_atomic_file.AtomicFileTests.test_new_file_mode_publishes_complete_private_text_and_preserves_existing_permissions",
        "scripts/lib/atomic_file.py",
        Replacement(
            "        with _flushed_temporary_file(path, content, mode=mode if mode is not None else 0o600) as temporary:\n" +
            "            if mode is not None:\n" +
            "                temporary.chmod(mode)\n" +
            "            elif path.exists():\n" +
            "                temporary.chmod(path.stat().st_mode)\n" +
            "            elif new_file_mode is not None:\n" +
            "                temporary.chmod(new_file_mode)\n" +
            "            else:\n" +
            "                temporary.chmod(_default_permissions(path))\n",
            "        if mode is not None:\n" +
            "            publish_mode = mode\n" +
            "        elif path.exists():\n" +
            "            publish_mode = path.stat().st_mode\n" +
            "        elif new_file_mode is not None:\n" +
            "            publish_mode = new_file_mode\n" +
            "        else:\n" +
            "            publish_mode = _default_permissions(path)\n" +
            "        with _flushed_temporary_file(path, content, mode=mode if mode is not None else 0o600) as temporary:\n" +
            "            temporary.chmod(publish_mode)\n",
        ),
    ),
    MoveSpec(
        "Atomic publication helper", 3,
        "scripts.lib.test_atomic_file.AtomicFileTests.test_new_file_mode_publishes_complete_private_text_and_preserves_existing_permissions",
        "scripts/lib/atomic_file.py",
        Replacement(
            "            if mode is not None:\n" +
            "                temporary.chmod(mode)\n" +
            "            elif path.exists():\n" +
            "                temporary.chmod(path.stat().st_mode)\n" +
            "            elif new_file_mode is not None:\n" +
            "                temporary.chmod(new_file_mode)\n" +
            "            else:\n" +
            "                temporary.chmod(_default_permissions(path))\n",
            "            default_mode = _default_permissions(path)\n" +
            "            if mode is not None:\n" +
            "                temporary.chmod(mode)\n" +
            "            elif path.exists():\n" +
            "                temporary.chmod(path.stat().st_mode)\n" +
            "            elif new_file_mode is not None:\n" +
            "                temporary.chmod(new_file_mode)\n" +
            "            else:\n" +
            "                temporary.chmod(default_mode)\n",
        ),
    ),
    MoveSpec(
        "Atomic publication helper", 5,
        "scripts.lib.test_atomic_file.AtomicFileTests.test_publication_failure_identifies_whether_the_complete_replacement_is_visible",
        "scripts/lib/atomic_file.py",
        CannotMove("The publication and its cleanup complete the helper. There is no later machine step."),
    ),
    MoveSpec(
        "GPU assigned trial handoff", 9,
        "scripts.aws_target.test_hana_placement.HanaGpuPlacementTests.test_refused_service_start_releases_its_slot",
        "scripts/aws_target/gpu_size_trial.py",
        Replacement(
            "            if not assigned_gpu_cleanup_confirmed(launch.trial):\n" +
            "                if assigned_gpu_cleanup_pending(launch.trial):\n" +
            "                    raise ValueError('The Hana GPU service has no cleanup confirmation')\n" +
            "                remove_unstarted_inputs()\n" +
            "                raise ValueError(f'The Hana GPU service did not start (status {status})')\n",
            "            if not assigned_gpu_cleanup_confirmed(launch.trial):\n" +
            "                cleanup_pending = assigned_gpu_cleanup_pending(launch.trial)\n" +
            "                remove_unstarted_inputs()\n" +
            "                if cleanup_pending:\n" +
            "                    raise ValueError('The Hana GPU service has no cleanup confirmation')\n" +
            "                raise ValueError(f'The Hana GPU service did not start (status {status})')\n",
        ),
    ),
)
