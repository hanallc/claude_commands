"""List exceptions to the config form rules."""

from dataclasses import dataclass
from enum import Enum, auto


class ExceptionLifetime(Enum):
    PERMANENT = auto()
    NO_REMOVAL_PHASE = auto()


@dataclass(frozen=True)
class RemoveInPhase:
    title: str


@dataclass(frozen=True)
class FileException:
    path: str
    reason: str
    until: ExceptionLifetime | RemoveInPhase


@dataclass(frozen=True)
class KeyException:
    path: str
    key: str
    reason: str
    until: ExceptionLifetime | RemoveInPhase


@dataclass(frozen=True)
class KeyPatternException:
    path: str
    pattern: str
    reason: str
    until: ExceptionLifetime | RemoveInPhase


@dataclass(frozen=True)
class ReaderException:
    path: str
    reads: tuple[str, ...]
    reason: str
    until: ExceptionLifetime | RemoveInPhase


@dataclass(frozen=True)
class VariableException:
    name: str
    reason: str
    until: ExceptionLifetime | RemoveInPhase


@dataclass(frozen=True)
class TunableLiteral:
    path: str
    name: str
    value: str
    stem: str
    key: str
    limit: str
    batch: RemoveInPhase


@dataclass(frozen=True)
class ExternalLiteral:
    path: str
    name: str
    reason: str


@dataclass(frozen=True)
class InternalLiteral:
    path: str
    name: str
    reason: str


READER_EXCEPTIONS: tuple[ReaderException, ...] = (
    ReaderException(
        "scripts/accounts/new_account.py", ("statusline.conf",),
        "Read the original rows of config/statusline.conf before adding an account color.",
        ExceptionLifetime.PERMANENT,
    ),
    ReaderException(
        "scripts/production/document_job.py", ("designer.md",),
        "Read config/designer.md as data.", ExceptionLifetime.PERMANENT,
    ),
    ReaderException(
        "scripts/direct/pass_record.py", ("direct.conf",),
        "Hash the exact bytes of config/direct.conf.",
        ExceptionLifetime.PERMANENT,
    ),
    ReaderException(
        "scripts/lint/lint_config.sh", ("lint.conf",),
        "Read config/lint.conf without a subshell and preserve its rows during edits.",
        ExceptionLifetime.PERMANENT,
    ),
    ReaderException(
        "scripts/statusline/codex_footer.py", ("statusline.conf",),
        "Read codex.render_timeout with the standard library: the Codex footer server loads no conf module.",
        ExceptionLifetime.PERMANENT,
    ),
    ReaderException(
        "scripts/statusline/statusline.sh", ("statusline.conf", "user_zone.conf"),
        "Read the zone in POSIX sh and pass the full color file to jq for color lookups.",
        ExceptionLifetime.PERMANENT,
    ),
    *(
        ReaderException(path, (file.rsplit("/", 1)[-1],), f"Read {file} as data.", ExceptionLifetime.PERMANENT)
        for path, file in (
            ("scripts/hooks/post-tool-use-random-ack.sh", "config/acknowledgements.txt"),
            ("scripts/hooks/session-start-ste.py", "config/simplified-technical-english.md"),
            ("scripts/hooks/stop-context-deferral.py", "config/context_deferral_patterns.txt"),
            ("scripts/lib/names.py", "config/names.toml"),
            ("scripts/lint/folder_audit.py", "config/rust_roots.txt"),
            ("scripts/lint/style_review.py", "config/review/style.md"),
            ("scripts/orphans/orphans.py", "config/orphans_expected.json"),
        )
    ),
    *(
        ReaderException(path, ("*",), "Read or write the requested config file.", ExceptionLifetime.PERMANENT)
        for path in (
            "scripts/lib/conf.py",
            "scripts/lib/conf.sh",
            "scripts/lib/conf_reads.py",
            "scripts/lib/live_settings.py",
        )
    ),
    ReaderException(
        "scripts/lib/waiting_rows.py", ("models.conf",),
        "Read models.conf to validate model colors during registry recovery.", ExceptionLifetime.PERMANENT,
    ),
)

VARIABLE_EXCEPTIONS: tuple[VariableException, ...] = (
    VariableException("MODELS_CONFIG_FILE", "Keep the exact registry path in a newly launched Claude worker.",
                      ExceptionLifetime.PERMANENT),
    VariableException("CODEX_CONFIG_FILE", "not a config file", ExceptionLifetime.PERMANENT),
)


LITERAL_INVENTORY: tuple[TunableLiteral | ExternalLiteral | InternalLiteral, ...] = (
    InternalLiteral(
        "scripts/production/fast_track.py", "CHECK_LIMIT_STATUS",
        "The check-gate child and its fast-track parent share this exit status for the time limit.",
    ),
    InternalLiteral(
        "scripts/lib/code_pin.py", "NEW_START_LIMIT",
        "Bound the new starts of one command. The module loads before the config reader.",
    ),
    InternalLiteral(
        "scripts/agents/pane_record.py", "ANCESTOR_LIMIT",
        "Bound the process walk that identifies a pane.",
    ),
    InternalLiteral(
        "scripts/aws_target/gpu_size_trial.py", "NEXTEST_LOG_TAIL_CHUNK_BYTES",
        "Read the nextest tail in fixed chunks.",
    ),
    InternalLiteral(
        "scripts/aws_target/gpu_size_trial.py", "ARCHIVE_SINGLE_PUT_BYTES",
        "Use one PUT for archives up to 5 GB.",
    ),
    InternalLiteral(
        "scripts/aws_target/gpu_size_trial.py", "ARCHIVE_PART_BYTES",
        "The uploader and cost calculation use the same fixed 128 MiB part size.",
    ),
    InternalLiteral(
        "scripts/aws_target/cargo_box.py", "MAX_LOG_RECORD",
        "The logger omits longer records to limit memory use for each record.",
    ),
    InternalLiteral(
        "scripts/aws_target/gate_fork_server.py", "REQUEST_LIMIT_BYTES",
        "Bound the size of one fork request from a waiter.",
    ),
    InternalLiteral(
        "scripts/aws_target/gpu_size_trial.py", "GPU_CLOSURE_COPY_PART_BYTES",
        "The regional copy uses 1 GiB parts, raised to stay within the 10,000-part S3 limit.",
    ),
    InternalLiteral(
        "scripts/aws_target/launch_watch.py", "ANCHOR_WINDOW_BYTES",
        "The journal anchor uses a fixed hash window in the saved format.",
    ),
    ExternalLiteral(
        "scripts/aws_target/ledger.py", "SPOT_PLACEMENT_AWS_24_HOUR_CONFIGURATION_LIMIT",
        "AWS sets the daily Spot placement configuration limit.",
    ),
    InternalLiteral(
        "scripts/aws_target/ledger.py", "_GATE_START_TARGET_BYTES",
        "Use the fixed 32 KiB size target for the compact gate record.",
    ),
    InternalLiteral(
        "scripts/aws_target/ledger.py", "_JOURNAL_BLOCK_BYTES",
        "Read the gate journal in 1 MiB blocks to bound the memory of one read.",
    ),
    ExternalLiteral(
        "scripts/aws_target/plan_run.py", "INLINE_TEMPLATE_LIMIT",
        "AWS CloudFormation sets the inline template body size limit.",
    ),
    InternalLiteral(
        "scripts/aws_target/quota_requests.py", "MAX_REQUESTED_VCPUS",
        "Validate AWS response counts against both limits in cloud_gate.conf.",
    ),
    InternalLiteral(
        "scripts/aws_target/teardown.py", "GATE_BUCKET_DELETE_RETRIES",
        "Bound retries when teardown finds objects in the gate bucket.",
    ),
    ExternalLiteral(
        "scripts/build_hold/build_hold.py", "RELEASE_NOTICE_RUN_LIMIT",
        "Linux limits one argv string to 128 KiB; 500 run lines keep one release notice under it.",
    ),
    InternalLiteral(
        "scripts/buildlog/store.py", "_READ_BLOCK_BYTES",
        "Read build log rows in 1 MiB blocks to bound the memory of one read.",
    ),
    InternalLiteral(
        "scripts/build_queue/admission_records.py", "FAMILY_LIMIT",
        "Bound the process walk that identifies the caller.",
    ),
    InternalLiteral(
        "scripts/build_queue/admission_wire.py", "ASSIGNMENT_MAX_BYTES",
        "The assignment file format has a fixed size limit.",
    ),
    InternalLiteral(
        "scripts/build_queue/admission_wire.py", "CLEANUP_STRING_MAX",
        "The cleanup protocol uses this bound in its packet size calculation.",
    ),
    InternalLiteral(
        "scripts/build_queue/admission_wire.py", "CLEANUP_STATUS_MAX",
        "The cleanup protocol stores status in a signed 64-bit range.",
    ),
    InternalLiteral(
        "scripts/build_queue/memory_feed.py", "PROCESS_DEPTH_LIMIT",
        "Bound the process walk that collects memory readings.",
    ),
    InternalLiteral(
        "scripts/build_queue/progress_profile.py", "_LOG_CHUNK_BYTES",
        "Read a progress log in fixed chunks.",
    ),
    InternalLiteral(
        "scripts/build_queue/scheduled_runs.py", "MAX_LOG_LINE",
        "Cap each displayed service log line at a fixed length.",
    ),
    InternalLiteral(
        "scripts/buildlog/index.py", "MARK_BYTES",
        "Use a fixed sample to identify an unchanged log prefix.",
    ),
    InternalLiteral(
        "scripts/buildlog/launches.py", "MARK_BYTES",
        "Use a fixed sample for the saved launch scan cursor.",
    ),
    InternalLiteral(
        "scripts/buildlog/repository.py", "LINT_COPY_ALLOCATION_BYTES",
        "Set the fixed size of a lint copy allocation id.",
    ),
    ExternalLiteral(
        "scripts/direct/phase_reservation.py", "CHECK_REQUEST_BYTES",
        "cargo-berth refuses a request above 16 KiB; the scopes of one check stay below that.",
    ),
    ExternalLiteral(
        "scripts/herdr/herdr.py", "_ARGUMENT_BYTES",
        "Linux refuses one command argument of 128 KiB.",
    ),
    ExternalLiteral(
        "scripts/herdr/herdr.py", "_SOCKET_TEXT_BYTES",
        "Herdr refuses a socket request of 1 MiB; the text leaves 4 KiB for the other fields.",
    ),
    InternalLiteral(
        "scripts/hooks/context_usage.py", "ANCESTOR_LIMIT",
        "Limit the search for the nearest Claude process to six processes.",
    ),
    InternalLiteral(
        "scripts/lib/prompt_ledger.py", "TAIL_BYTES",
        "Read the last line of a month file from a fixed tail.",
    ),
    InternalLiteral(
        "scripts/lib/python_startup/sitecustomize.py", "_DIRECT_TEST_MAX_CASES",
        "A direct test run outside the queue runs one test function (List 286).",
    ),
    InternalLiteral(
        "scripts/lib/python_startup/runtime_test_proof.py", "_GATE_ANCESTOR_LIMIT",
        "Bound the gate ancestor scan during Python startup.",
    ),
    InternalLiteral(
        "scripts/lib/python_startup/runtime_test_proof.py", "_GATE_ENVIRONMENT_LIMIT",
        "Bound environment reads during Python startup.",
    ),
    InternalLiteral(
        "scripts/lib/removal_guard.py", "LIST_NAME_TOKEN_BYTES",
        "Name each removal list file with a fixed-size random token.",
    ),
    InternalLiteral(
        "scripts/mac_test/floor_claims.py", "DIAGNOSTIC_FIELD_CHARS",
        "Keep each displayed diagnostic field to a fixed length.",
    ),
    ExternalLiteral(
        "scripts/message/postmaster.py", "MAX_SAFE_INTEGER",
        "JavaScript Number.MAX_SAFE_INTEGER limits exact integer exchange with the browser.",
    ),
    ExternalLiteral(
        "scripts/message/send.py", "CLAUDE_RELAY_MAX_BYTES",
        "Claude Code caps relay requests at one Mi UTF-16 code units.",
    ),
    InternalLiteral(
        "scripts/message/send.py", "POSITION_TAIL_BYTES",
        "Bound the end of a line that identifies a saved transcript position.",
    ),
    InternalLiteral(
        "scripts/message/send.py", "RELAY_TIME_MARGIN_SECONDS",
        "Start a receipt scan this long before the attempt, because record times are not exactly in order.",
    ),
    ExternalLiteral(
        "scripts/message/send.py", "SEND_MESSAGE_SUMMARY_LIMIT",
        "Claude Code measures the SendMessage summary limit in UTF-16 code units.",
    ),
    ExternalLiteral(
        "scripts/notify/phone_footer.py", "MESSAGE_MAX",
        "The Pushover Message API sets the message character limit.",
    ),
    ExternalLiteral(
        "scripts/notify/pushover.py", "TITLE_MAX",
        "The Pushover Message API sets the title character limit.",
    ),
    ExternalLiteral(
        "scripts/prioritize/strip_generated.py", "PACKET_DATA_LIMIT",
        "Git pkt-line sets the payload limit after the four-byte header.",
    ),
    InternalLiteral(
        "scripts/lint/scratch_references.py", "BLOCK_BYTES",
        "Read notes in fixed blocks, so a large file does not fill the memory.",
    ),
    InternalLiteral(
        "scripts/lint/scratch_references.py", "REACH_BYTES",
        "The path pattern reads this many bytes before and after an id, and the overlap of two blocks follows it.",
    ),
    InternalLiteral(
        "scripts/production/hand_made_route.py", "CHUNK_BYTES",
        "Copy command output in fixed chunks.",
    ),
    InternalLiteral(
        "scripts/production/merge_checkpoint.py", "BATCH_RESUME_MAX_BYTES",
        "Bound the bytes read from a saved batch record while the origin ledger is locked.",
    ),
    InternalLiteral(
        "scripts/production/merge_group_record.py", "_DONE_LIMIT",
        "Keep the 300 most recent completed merge groups, as specified in the List 2467 plan.",
    ),
    InternalLiteral(
        "scripts/review_links/capture_profile.py", "MEMORY_FREE_BYTES",
        "Leave memory for the 12 MB Firefox profiles of the pictures that run at the same time.",
    ),
    InternalLiteral(
        "scripts/review_links/form_nonce.py", "NONCE_BYTES",
        "Each form of a page carries a random value of this fixed size.",
    ),
    InternalLiteral(
        "scripts/review_links/new_item_dialog.py", "MAX_REQUEST_ID_LENGTH",
        "Bound the request ID that identifies a submission.",
    ),
    InternalLiteral(
        "scripts/review_links/record_table.py", "MAX_WINDOW_ROWS",
        "The page and the server share the row limit for one Studio batch request.",
    ),
    InternalLiteral(
        "scripts/review_links/reply_tokens.py", "KEY_BYTES",
        "Reply tokens use a fixed 32-byte key.",
    ),
    InternalLiteral(
        "scripts/review_links/serve.py", "FALLBACK_SAVE_BYTES",
        "Bound a save when the page server starts and cannot read the settings file.",
    ),
    InternalLiteral(
        "scripts/review_links/studio_page.py", "MAX_AVATAR_BYTES",
        "Cap a Studio avatar upload at a fixed size.",
    ),
    InternalLiteral(
        "scripts/statusline/rebuild_row.py", "CHANGE_LIMIT",
        "Show a fixed number of changes in the rebuild row.",
    ),
    InternalLiteral(
        "scripts/style/style_footprint.py", "FILE_CHANGED_LINE_LIMIT",
        "Check 5 of docs/style_production.md fixes the size threshold.",
    ),
    ExternalLiteral(
        "scripts/usage/collect.py", "MAX_SQLITE_INTEGER",
        "SQLite INTEGER uses a signed 64-bit range.",
    ),
    InternalLiteral(
        "scripts/usage/context_economy_cache.py", "ANCHOR_BYTES",
        "Use a fixed sample to verify the cached scan position.",
    ),
    InternalLiteral(
        "scripts/whoami/run_out.py", "ESTIMATE_STEP_LIMIT",
        "Keep the one-decimal estimate one display step under the next whole reading.",
    ),
)


DATA_FILES: tuple[FileException, ...] = tuple(
    FileException(path, "data, rule 10", ExceptionLifetime.PERMANENT)
    for path in (
        "config/names.toml",
        "config/cargo-fmt-allowlist.json",
        "config/aws-build-tailscale.json",
        "config/orphans_expected.json",
        "config/settings-orders.json",
        "config/bake_textures_example.json",
        "config/rust_roots.txt",
        "config/acknowledgements.txt",
        "config/context_deferral_patterns.txt",
    )
)

DATA_SUFFIXES: tuple[str, ...] = (".md",)

PENDING_TOML_FILES: tuple[FileException, ...] = ()

FORMAT_FILES: tuple[FileException, ...] = ()

KEY_FORM_FILES: tuple[FileException, ...] = (
    FileException("config/models.conf", "Catalog keys use model IDs.", ExceptionLifetime.PERMANENT),
)

KEY_FORM_KEYS: tuple[KeyException, ...] = tuple(
    KeyException(f"config/{stem}.conf", key, reason, until)
    for stem, reason, until, keys in (
        ("build_targets", "The registry omits cargo-aws until Nate enables the lane.", ExceptionLifetime.NO_REMOVAL_PHASE, (
            "enabled.cargo-aws",
            "kind.cargo-aws",
            "platform.cargo-aws",
            "settings.cargo-aws",
        )),
        ("build_targets", "Lane keys use repository names as recorded.", ExceptionLifetime.PERMANENT, (
            "cap.cargo-aws.cargo-liner",
            "lanes.cargo-aws.cargo-liner",
            "lanes.mac.cargo-liner",
            "lanes.natedev.cargo-liner",
            "needs.cargo-aws.cargo-liner",
        )),
        ("build_admission", "The build queue uses hyphenated program and repository names.", ExceptionLifetime.PERMANENT, (
            "peak_hold_seconds.test-affected",
            "program_first_peak_gib.hand-made",
            "program_first_peak_gib.rust-analyzer",
            "program_first_peak_gib.test-affected",
            "program_probe_arguments.rust-analyzer",
        )),
        ("build_folders", "The folder rules use hyphenated repository and build names.", ExceptionLifetime.PERMANENT, (
            "patterns.legacy-stable",
            "patterns.legacy-unique",
            "prefixes.admit-sock",
            "prefixes.admit-test",
            "prefixes.bulk-rule-test",
            "prefixes.bump-gate",
            "prefixes.checkpoint-doc",
            "prefixes.checkpoint-paths",
            "prefixes.ci-point",
            "prefixes.copies-index",
            "prefixes.copy-watch",
            "prefixes.fast-track",
            "prefixes.fast-track-check",
            "prefixes.fast-track-index",
            "prefixes.fast-track-promote",
            "prefixes.fast-track-restore-index",
            "prefixes.linux-cache-stage",
            "prefixes.linux-step",
            "prefixes.merge-gate",
            "prefixes.production-scratch",
            "prefixes.promotion-index",
            "prefixes.queue-place",
            "prefixes.rust-release-trial",
            "prefixes.style-review",
            "prefixes.style-sync-lint",
            "prefixes.suite-module",
            "prefixes.targeted-test",
            "prefixes.verify-copy",
            "prefixes.verify-hold",
            "prefixes.verify-tree",
            "removal.path_templates.nates-macbook-pro-2023",
        )),
        ("build_steps", "The build steps use hyphenated step names.", ExceptionLifetime.PERMANENT, (
            "about.between-steps",
            "about.build-step",
            "about.cargo-bench",
            "about.cargo-build",
            "about.cargo-check",
            "about.cargo-clippy",
            "about.cargo-doc",
            "about.cargo-fix",
            "about.cargo-fmt",
            "about.cargo-install",
            "about.cargo-mend",
            "about.cargo-miri",
            "about.cargo-nextest",
            "about.cargo-run",
            "about.cargo-rustc",
            "about.cargo-rustdoc",
            "about.cargo-test",
            "about.ci-bench",
            "about.ci-nextest",
            "about.codex-servers",
            "about.compiler-cache",
            "about.gate-job",
            "about.mac-unavailable",
            "about.test-affected",
            "about.test-all",
            "about.test-modules",
            "about.test-nightly",
            "about.unowned-processes",
            "about.verify-build",
            "about.verify-check",
            "about.verify-doc",
            "about.verify-example",
            "about.verify-final",
            "about.verify-lint",
            "about.verify-test",
            "names.fast-track",
            "names.hand-made",
            "names.test-affected",
            "names.test-all",
            "names.test-modules",
            "names.test-nightly",
            "names.toolchain-trial",
        )),
        ("copies", "The allow list uses script paths as keys.", ExceptionLifetime.PERMANENT, (
            "allow.agents/shutdown.py",
            "allow.bevy_migration_plan/bevy_migration_ensure_repo.sh",
            "allow.copies/copies.py",
            "allow.lib/build_folders.py",
            "allow.production/add_unit.py",
            "allow.style/add_style.py",
            "allow.worktree/make_worktree.sh",
            "allow.worktree/worktrees.py",
        )),
        ("disks", "The drive labels use mount paths as keys.", ExceptionLifetime.PERMANENT, (
            "name./",
            "name./build",
        )),
        ("mac_test", "The Mac test rules use repository names.", ExceptionLifetime.PERMANENT, (
            "linux_only..claude",
            "linux_only.cargo-liner",
            "offload_exclude..claude",
        )),
        ("statusline", "The colors use role, background, and model names.", ExceptionLifetime.PERMANENT, (
            "background.codex-pair",
            "model.claude-fable-5-1",
            "model.claude-opus-5-5",
            "model.gpt-6.2-astra",
            "model.gpt-6.2-sol",
            "role.unit-director",
        )),
    )
    for key in keys
)

KEY_FORM_PATTERNS: tuple[KeyPatternException, ...] = (
    KeyPatternException(
        "config/producer_map.conf", r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
        "producer_map.py set adds rows keyed by staff UUIDs.", ExceptionLifetime.PERMANENT,
    ),
)

SECTION_FILES: tuple[FileException, ...] = (
    FileException("config/models.conf", "The registry uses sections.", ExceptionLifetime.PERMANENT),
)

BLANK_LINE_FILES: tuple[FileException, ...] = ()
