"""Apply the shared configuration fixture rules."""
from __future__ import annotations

from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from decimal import Decimal, DecimalException
from functools import lru_cache
import math
from pathlib import Path
import re
from typing import Protocol

from scripts.lib import conf_reads


class FixtureSetting(Protocol):
    @property
    def value(self) -> str: ...

    @property
    def limit(self) -> str: ...

    @property
    def line(self) -> int: ...


type SettingsReader = Callable[[str], Mapping[str, FixtureSetting]]
type NumberReader = Callable[[str], Decimal]


def main_checkout_setting(word: str, checkout: Path) -> str:
    """Set the main checkout for a fixture repo."""
    return f"main_checkout.{word}={checkout}\n"


@contextmanager
def host_account_home(home: Path) -> Generator[None]:
    """Set the home in the fixture host account record."""
    import os
    import pwd
    from unittest.mock import patch

    get_account = pwd.getpwuid

    def account(uid: int) -> pwd.struct_passwd:
        original = get_account(uid)
        if uid != os.getuid():
            return original
        return pwd.struct_passwd((*original[:5], str(home), original.pw_shell))

    with patch.object(pwd, "getpwuid", account):
        yield


def worktree_build_root_settings(root: Path) -> str:
    """Set a private build root and its removal templates for the current host."""
    from scripts.lib import conf, removal_guard

    host = conf.local_host_key_name()
    templates = " ".join(str(root.joinpath(*form.value)) for form in removal_guard.Form)
    return f"roots.build.{host}={root}\nremoval.path_templates.{host}={templates}\n"


APPROVED_MODEL_PROFILES = """
[roles]
producer=claude:fable:high
showrunner=claude:opus:high
unit=claude:opus:xhigh
worker.implement=codex:sol:high
worker.test=codex:sol:high
worker.fix=codex:sol:high
worker.review=codex:sol:high
designer=codex:astra:xhigh
reviewer=codex:astra:xhigh
"""

APPROVED_CLI_CHOICES = """
# one of: claude, codex
family=claude

# one of: claude, codex
merge_branch.family=codex

# agent: codex
merge_branch.codex.model=gpt-test:medium

# one of: default, fast, flex, pace
merge_branch.codex.service_tier=fast
"""


_SESSION_RETRIES_FIXTURE = """# whole: 1..
registry_reads=4

# range: 0..
registry_delay_seconds=0.1
"""


def write_session_retries_fixture(directory: Path) -> None:
    """Supply the session registry retry policy to a private config folder."""
    path = directory / "session_retries.conf"
    if not path.exists():
        directory.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(_SESSION_RETRIES_FIXTURE, encoding="utf-8")


# Give fixtures short deadlines and the word values their tests expect.
# Explicit fixture settings take precedence.
TEST_CONFIG_DEFAULTS = {
    "accounts.conf": (
        "usage_stale_minutes=10\n"
        "notes_directory=~/rust/hanadocs/agents\n"
        "quota_relay_timeout_seconds=30\n"
        "quota_edit_timeout_seconds=30\n"
        "account_command_timeout_seconds=15\n"
        "claude_usage_timeout_seconds=15\n"
        "codex_close_timeout_seconds=3\n"
        "codex_version_timeout_seconds=15\n"
        "codex_update_timeout_seconds=30\n"
        "login_probe_timeout_seconds=30\n"
        "role_map_timeout_seconds=20\n"
        "login_peer_read_timeout_seconds=30\n"
        "codex_credit_accounts=none\n"
        "no_worker_mode_fyi=morty dwight\n"
        "no_worker_mode_on=Codex workers have no capacity. Send no assign. Do your current work yourself: write the code, run the tests and do the reviews directly. Keep to this rule until the workers-back notice arrives.\n"
        "no_worker_mode_off=Codex workers are up again. Use workers again. This notice ends no-worker mode.\n"
        "login_probe_directory=/tmp\n"
        "nixos_repository_root=/etc/nixos\n"
        "home_nixos_repository_root=~/nixos\n"
        "trust.folders=~/worktrees\n"
        "login_sitting_machine=natedev\n"
        "login_sitting_first=2026-11-17T10:00:00-05:00\n"
    ),
    "adhoc_review.conf": (
        "simplify_report_recipient=morty\n"
    ),
    "aws_page.conf": (
        "output_folder=~/.local/share/review-links/x2tl3v\n"
    ),
    "aws_target.conf": (
        "gpu_size_trial_preflight_timeout_s=30\n"
        "notification_timeout_s=30\n"
        "aws_timeout_s=30\n"
        "snapshot_notification_timeout_s=30\n"
        "deployment_timeout_s=30\n"
        "stack_wait_timeout_s=30\n"
        "box_setup_timeout_s=60\n"
        "limit_action=drain\n"
        "accounting_zone=UTC\n"
        "cost_explorer_change_recipient=bob\n"
        "cost_explorer_tag_key=BuildTarget\n"
        "cost_explorer_tag_value=aws-build\n"
        "instance_type=m7a.4xlarge\n"
        "notification_recipient=builds\n"
        "region=us-east-2\n"
        "credentials_profile=build-scaler\n"
        "deployment_profile=build-admin\n"
        "stack_name=aws-build\n"
        "ami_id=ami-07bfb1e3c271e2e69\n"
        "availability_zone=us-east-2c\n"
        "vpc_id=vpc-02b2101974d585198\n"
        "subnet_id=subnet-013611edfb0913d71\n"
        "notification_email_file=~/.config/aws-build/notification-email\n"
        "root_device_name=/dev/xvda\n"
        "scaler_user_name=build-scaler\n"
        "admin_secret_file=~/.config/aws-build/admin.gpg\n"
    ),
    "behavior_check.conf": "enabled=true\n",
    "build_admission.conf": (
        "min_pass_gap_seconds=0\n"
        "running_pass_seconds=5\n"
        "waiting_pass_seconds=1\n"
        "wait_reply_seconds=30\n"
        "query_timeout_seconds=0.5\n"
        "reconnect_seconds=2\n"
        "silence_seconds=30\n"
        "source_check_seconds=1\n"
        "source_settle_seconds=2\n"
        "ci_label=hana CI · {runner} · {job}\n"
        "ci_memory_slice=hana-ci.slice\n"
        "program_probe_arguments.rust-analyzer=--version --help -V -h\n"
    ),
    "build_folders.conf": (
        "roots.system=/tmp\n"
        "roots.build=~/build\n"
        "roots.build.natedev=/build\n"
        "names.suffix_characters=abcdefghijklmnopqrstuvwxyz0123456789_\n"
        "patterns.legacy-unique={purpose}{suffix}\n"
        "slots.wait_seconds=30\n"
        "locks.probe_wait_seconds=0.25\n"
        "locks.probe_retry_seconds=0.005\n"
        "patterns.tool={purpose}{suffix}\n"
        "roots.workspace=~/worktrees\n"
        "folders.check=report\n"
        "prefixes.queue-place=queue-place-\n"
        "patterns.scratch={purpose}-{suffix}\n"
        "roots.session=~/session\n"
        "prefixes.verify-hold=verify-hold.{owner}.\n"
        "roots.scratch=/tmp/claude/scratch\n"
        "roots.temporary=${TMPDIR}/builds\n"
        "patterns.editable={repository}-{owner}/{purpose}\n"
        "prefixes.verify-copy=verify-copy.{owner}.\n"
        "patterns.legacy-stable={purpose}\n"
        "repo_word.claude_commands=claude\n"
        "roots.gate=/dev/shm\n"
        "roots.copies=/tmp/claude/copies\n"
        "roots.session.natedev=/session\n"
        "removal.path_templates.natedev=/build/<repo>/<unit>/<short> /build/<repo>/<unit>/<number> /build/<repo>/ci/<number> /build/<repo>/<unit> /build/<repo> /build/<repo>/main\n"
        "removal.path_templates.nates-macbook-pro-2023=~/build/<repo>/<unit>/<short> ~/build/<repo>/<unit>/<number> ~/build/<repo>/ci/<number> ~/build/<repo>/<unit> ~/build/<repo> ~/build/<repo>/main\n"
        "patterns.named={showrunner}-{unit}/{work}-{purpose}\n"
        "patterns.temporary={repository}/{owner}-{purpose}-{suffix}\n"
        "patterns.gate={purpose}-{suffix}\n"
        "patterns.standing={repository}/{owner}-gate{suffix}\n"
        "patterns.target={purpose}\n"
        "prefixes.targeted-test=targeted-test-\n"
        "prefixes.merge-gate=merge-gate-\n"
        "prefixes.suite-module={owner}-\n"
        "prefixes.merge-gate-nightly=merge-gate-nightly-\n"
        "prefixes.promotion-index=promotion-index-\n"
        "prefixes.fast-track-index=fast-track-index-\n"
        "prefixes.fast-track-check=fast-track-check-\n"
        "prefixes.fast-track-restore-index=fast-track-restore-index-\n"
        "prefixes.fast-track-promote=fast-track-promote-\n"
        "prefixes.fast-track=fast-track-\n"
        "prefixes.production-scratch=production-scratch-\n"
        "prefixes.bump-gate=bump-gate-\n"
        "prefixes.ci-point=ci-point-\n"
        "prefixes.bulk-rule-test=bulk-rule-test-\n"
        "prefixes.style-sync-lint=style-sync-lint-\n"
        "prefixes.rust-release-trial=rust-release-trial-{owner}\n"
        "prefixes.verify-tree=verify-tree.{owner}.\n"
        "prefixes.copies-index=copies-index-\n"
        "prefixes.admit-test=admit-test-\n"
        "prefixes.admit-sock=admit-sock-\n"
        "prefixes.copy-watch=copy-watch.\n"
        "prefixes.linux-cache-stage=.{owner}.\n"
        "prefixes.linux-step=.linux-step-\n"
        "prefixes.style-review={owner}-\n"
        "prefixes.checkpoint-doc=checkpoint-doc-\n"
        "prefixes.checkpoint-paths=checkpoint-paths-\n"
        "forms.build.natedev=per-unit\n"
        "forms.build.mac=per-repository\n"
        "forms.build.mac-linux=per-repository\n"
    ),
    "build_steps.conf": (
        "changes.default=no branch\n"
        "changes.integrate={branch} branch\n"
        "changes.promote=main branch\n"
        "names.ci=CI\n"
        "names.fast-track=fast track\n"
        "names.gate=gate\n"
        "names.hand-made=hand made\n"
        "names.integrate=integrate\n"
        "names.promote=promote\n"
        "names.test-affected=test affected\n"
        "names.test-all=test all\n"
        "names.test-modules=test named\n"
        "names.test-nightly=test nightly\n"
        "names.toolchain-trial=toolchain trial\n"
        "prose.gate=the gate\n"
        "prose.build=release build\n"
        "about.integrate=Merges the checkpoint into the {branch} branch, runs every test module, then pushes {branch}\n"
        "about.test-all=Runs every test module\n"
        "about.test-modules=Runs {modules} named test modules\n"
        "about.test-affected=Runs the test modules that the change affects\n"
        "about.test-nightly=Tests the {branch} branch each night and records a red result with its owner\n"
        "about.promote=Publishes the {branch} branch to main and the Mac\n"
        "about.gate-job=Runs a merge or test job\n"
        "about.verify-check=Checks that the libraries and binaries compile\n"
        "about.verify-test=Runs the selected tests\n"
        "about.verify-lint=Checks the code and formatting\n"
        "about.verify-doc=Builds documentation from the staged code\n"
        "about.verify-final=Checks the workspace targets and runs the selected tests\n"
        "about.verify-build=Builds the selected binaries\n"
        "about.verify-example=Checks the selected examples\n"
        "about.ci=Runs the CI builds and tests\n"
        "about.ci-bench=Runs the selected benchmarks for CI\n"
        "about.ci-nextest=Runs the selected tests for CI\n"
        "about.cargo=Runs a Cargo step\n"
        "about.cargo-build=Builds the selected targets\n"
        "about.cargo-check=Checks that the selected targets compile\n"
        "about.cargo-clippy=Checks the code for problems\n"
        "about.cargo-test=Runs the selected tests\n"
        "about.cargo-nextest=Runs the selected tests\n"
        "about.cargo-run=Builds and runs the selected program\n"
        "about.cargo-bench=Runs the selected benchmarks\n"
        "about.cargo-doc=Builds documentation\n"
        "about.cargo-rustc=Compiles the selected code\n"
        "about.cargo-rustdoc=Builds documentation\n"
        "about.cargo-fix=Applies compiler fixes\n"
        "about.cargo-install=Builds and installs the selected program\n"
        "about.cargo-miri=Checks the selected tests for memory errors\n"
        "about.cargo-mend=Checks the code style\n"
        "about.cargo-fmt=Formats the Rust code\n"
        "about.compiler-cache=This cache stores compiled code for reuse\n"
        "about.unowned-processes=These processes run outside the queue\n"
        "about.codex-servers=These processes serve Codex sessions\n"
        "about.between-steps=Holds memory between build steps\n"
        "about.mac-unavailable=The Mac memory reading is not available\n"
        "about.build-step=Runs a build step\n"
    ),
    "build_targets.conf": (
        "targets=hana-aws,mac,mac-linux,natedev\n"
        "# what: The repositories we build or test ourselves. The Build limits table shows one row for each.\n"
        "repositories=claude_commands hana bevy bevy_brp cargo-liner nateroids obsidian_knife studio\n"
        "pinned_targets=hana-gpu\n"
        "kind.hana-gpu=ssh\n"
        "platform.hana-gpu=linux\n"
        "settings.hana-gpu=cloud_gate.conf\n"
        "kind.natedev=local\n"
        "platform.natedev=linux\n"
        "kind.mac=ssh\n"
        "platform.mac=macos\n"
        "settings.mac=mac_test.conf\n"
        "kind.mac-linux=ssh\n"
        "platform.mac-linux=linux\n"
        "settings.mac-linux=mac_linux.conf\n"
        "enabled.natedev=on\n"
        "enabled.mac=on\n"
        "enabled.claude-aws=on\n"
        "enabled.hana-aws=on\n"
        "enabled.hana-gpu=on\n"
        "lanes.natedev.claude_commands=unlimited\n"
        "lanes.natedev.hana=unlimited\n"
        "lanes.natedev.cargo-liner=unlimited\n"
        "lanes.natedev.fixture=unlimited\n"
        "lanes.natedev.case=unlimited\n"
        "lanes.natedev.hana.gpu_tests=1\n"
        "lanes.claude-aws.claude_commands=9\n"
        "# range: 0.01..10\n"
        "cap.claude-aws.claude_commands=0.80\n"
        "needs.claude-aws.claude_commands=cpu\n"
        "lanes.hana-aws.hana=1\n"
        "lanes.hana-gpu.hana=1\n"
        "# range: 0.01..10\n"
        "cap.hana-gpu.hana=0.25\n"
        "needs.hana-gpu.hana=cpu\n"
        "lanes.hana-gpu.hana.gpu_tests=4\n"
        "# range: 0.01..10\n"
        "cap.hana-gpu.hana.gpu_tests=0.25\n"
        "needs.hana-gpu.hana.gpu_tests=gpu\n"
        "lanes.mac.hana=1\n"
        "lanes.mac.bevy_brp=1\n"
        "lanes.mac.cargo-liner=1\n"
        "lanes.mac.claude_commands=1\n"
        "lanes.mac.fixture=1\n"
        "lanes.mac.case=1\n"
        "lanes.mac.peer=1\n"
        "lanes.mac-linux.claude_commands=1\n"
        "lanes.exempt_unit=natemerge\n"
        "enabled.mac-linux=on\n"
        "kind.hana-aws=ssh\n"
        "platform.hana-aws=linux\n"
        "settings.hana-aws=hana_aws.conf\n"
        "notices.mac=on\n"
        "hold_sender_timeout_seconds=30\n"
        "sync.connect_timeout_s=10\n"
        "sync.reach_timeout_s=30\n"
        "sync.rsync_timeout_s=60\n"
        "vault.lock_retries=5\n"
        "vault.lock_retry_delay_s=1\n"
        "loopback.command_timeout_s=60\n"
        "loopback.shell_timeout_s=30\n"
        "default_target=natedev\n"
        "kind.claude-aws=scaler\n"
        "settings.claude-aws=cloud_gate.conf\n"
        "sync.hosts.aws=aws-build\n"
        "sync.hosts.mac=Mac,Nates-MacBook-Pro-2023,mac,macbook\n"
        "sync.hosts.natedev=natedev\n"
        "vault.question_production=natedev\n"
    ),
    "buildlog.conf": "index_read_wait_seconds=1\n",
    "change_review.conf": (
        "review_links_directory=~/.local/share/review-links\n"
        "lists_directory=~/rust/hanadocs/change-review\n"
    ),
    "cloud_gate.conf": (
        "execution_transport=hana-gpu\n"
        "gpu_setup_dry_run_retry_timeout_s=30\n"
        "gpu_setup_dry_run_retry_interval_s=5\n"
        "spot_price_live_read_timeout_s=3\n"
        "git_network_timeout_s=30\n"
        "api_timeout_s=30\n"
        "termination_timeout_s=30\n"
        "expiry_timeout_s=30\n"
        "module_time_limit_s=60\n"
        "gpu_size_trial_result_poll_s=10\n"
        "result_poll_s=2\n"
        "result_margin_s=60\n"
        "credential_file=~/.config/aws-build/credentials\n"
        "clone_url=https://github.com/natepiano/claude_commands.git\n"
        "regions=us-east-2 us-west-2 eu-north-1 eu-south-2 us-east-1 us-west-1 eu-south-1 eu-west-1 eu-west-2 eu-west-3 eu-central-1\n"
        "spot_candidate_regions=us-east-2 us-west-2 eu-north-1 eu-south-2 us-east-1 us-west-1 eu-south-1 eu-west-1 eu-west-2 eu-west-3 eu-central-1\n"
        "gpu_size_trial_gp3_usd_per_gib_month_by_region={\"eu-central-1\":0.0952,\"eu-north-1\":0.0836,\"eu-south-1\":0.0924,\"eu-south-2\":0.088,\"eu-west-1\":0.088,\"eu-west-2\":0.0928,\"eu-west-3\":0.0928,\"us-west-1\":0.096}\n"
        "gpu_size_trial_spot_max_usd_per_hour={\"g6.xlarge\":0.81,\"g6.2xlarge\":0.98,\"g6.4xlarge\":1.32,\"g6.8xlarge\":2.01,\"g4dn.xlarge\":0.53}\n"
        "gpu_instance_types=g6.xlarge g4dn.xlarge g4ad.xlarge g5.xlarge\n"
        "hana_gpu_repository=https://github.com/hanallc/hana\n"
        "hana_gpu_instance_types=g4dn.2xlarge g6.2xlarge\n"
        "hana_gpu_spot_max_usd_per_hour={\"g4dn.2xlarge\":0.75,\"g6.2xlarge\":0.98,\"g6.4xlarge\":1.32,\"g6.8xlarge\":2.01}\n"
        "hana_cpu_spot_max_usd_per_hour={\"c7a.4xlarge\":0.25}\n"
        "region_transfer_usd={\"eu-west-1\":0.0002,\"eu-west-2\":0.0002,\"eu-west-3\":0.0002,\"eu-central-1\":0.0002}\n"
        "region_extra_gate_seconds={}\n"
        "unmeasured_region_extra_seconds={\"eu-south-1\":15,\"eu-west-1\":15,\"eu-west-2\":15,\"eu-west-3\":15,\"eu-central-1\":15}\n"
        "instance_types.default=c7a.8xlarge m7a.8xlarge\n"
        "instance_types.allowed_for_testing=\n"
        "price_compare_instance_types=m7a.4xlarge m7a.8xlarge\n"
        "machines=c7a.8xlarge cpu 32, m7a.8xlarge cpu 32, c7a.4xlarge cpu 16, m7a.4xlarge cpu 16\n"
        "test_machines=g4dn.2xlarge gpu 8, g6.2xlarge gpu 8, g6.4xlarge gpu 16\n"
        "# range: 0.01..10\n"
        "cap.trial=1.00\n"
        "trial_branch_prefix=aws-trial\n"
        "packages=git python3 cargo rustc rustup cargo-nextest uv curl openssh rsync gnupg ripgrep jq gcc pkg-config tmux taplo zsh bash gh sqlite chromium nodejs util-linux bubblewrap noto-fonts hack-font imagemagick firefox\n"
    ),
    "codex_daemon.conf": (
        "timeout_seconds=5.0\n"
        "queue_timeout_seconds=30\n"
        "agents_slice=app-agents.slice\n"
    ),
    "console.conf": (
        "page.accounts.label=Accounts\n"
        "page.accounts.icon=users\n"
        "page.accounts.title=Accounts\n"
        "page.accounts.url=python:scripts.review_links.accounts_page:page_url\n"
        "page.accounts.owner=8f90aab3-fd40-47ea-8d7a-2858d9c26d6e\n"
        "page.aws.label=AWS\n"
        "page.aws.icon=cloud\n"
        "page.aws.title=AWS\n"
        "page.aws.url=python:scripts.aws_target.aws_page:page_url\n"
        "page.aws.owner=be0d886f-1fae-4a41-abde-984a9f3226c2\n"
        "page.aws_machines.label=AWS Machines\n"
        "page.aws_machines.icon=server\n"
        "page.aws_machines.title=AWS Machines\n"
        "page.aws_machines.url=python:scripts.aws_target.machines_page:page_url\n"
        "page.aws_machines.owner=be0d886f-1fae-4a41-abde-984a9f3226c2\n"
        "page.builds.label=Builds\n"
        "page.builds.icon=hammer\n"
        "page.builds.title=Builds\n"
        "page.builds.url=python:scripts.build_queue.memory_feed:page_url\n"
        "page.builds.owner=51505394-82db-43d3-a528-136f4ee38d7a\n"
        "page.disks.label=Disks\n"
        "page.disks.icon=hard-drive\n"
        "page.disks.title=Disks\n"
        "page.disks.url=python:scripts.disks.disks_page:page_url\n"
        "page.disks.owner=96b016bf-87cf-4a19-af7a-77425852c2e2\n"
        "page.alerts.label=Alerts\n"
        "page.alerts.icon=bell\n"
        "page.alerts.title=Alerts\n"
        "page.alerts.url=python:scripts.review_links.alerts_page:page_url\n"
        "page.alerts.owner=8f90aab3-fd40-47ea-8d7a-2858d9c26d6e\n"
        "page.images.label=Images\n"
        "page.images.icon=image\n"
        "page.images.title=Images\n"
        "page.images.url=python:scripts.review_links.images:page_url\n"
        "page.images.items=python:scripts.review_links.images:waiting_images\n"
        "page.images.owner=20b0427d-945b-4c40-bb24-a6bec83dd648\n"
        "page.list.owner=01a18dbb-7e8f-7641-b3dd-bb2071ab9d7a\n"
        "page.studio.label=Studio\n"
        "page.studio.icon=clapperboard\n"
        "page.studio.title=The Studio\n"
        "page.studio.url=python:scripts.review_links.studio_page:page_url\n"
        "page.studio.owner=01a18dbb-7e8f-7641-b3dd-bb2071ab9d7a\n"
        "page.review.label=Review\n"
        "page.review.icon=inbox\n"
        "page.review.title=Review\n"
        "page.review.url=python:scripts.review_links.review_page:page_url\n"
        "page.review.items=python:scripts.review_links.review_page:waiting_items\n"
        "page.review.owner=20b0427d-945b-4c40-bb24-a6bec83dd648\n"
        "page.placement_disk.label=Placement disk POC\n"
        "page.placement_disk.icon=torus\n"
        "page.placement_disk.title=Placement disk POC\n"
        "page.placement_disk.url=python:scripts.review_links.placement_disk:page_url\n"
        "page.placement_disk.owner=20b0427d-945b-4c40-bb24-a6bec83dd648\n"
        "placement_disk.file=~/rust/hanadocs/poc/placement-disk/placement-disk.html\n"
        "rebuilds.url=python:scripts.review_links.change_page:rebuilds_url\n"
        "page.rebuilds.owner=96b016bf-87cf-4a19-af7a-77425852c2e2\n"
        "owner.default=20b0427d-945b-4c40-bb24-a6bec83dd648\n"
        "for_you.host=natedev\n"
    ),
    "context_economy.conf": (
        "settings_keys=autoCompactWindow precomputeCompactionEnabled model\n"
        "codex_settings_keys=model_reasoning_effort model_context_window model_auto_compact_token_limit\n"
        "files=commands/unit/direct.md docs/direct/write_prompt_contract.md\n"
    ),
    "context_usage.conf": (
        "message=off\n"
    ),
    "copies.conf": (
        "remote_registry=~/.local/state/copies/remote-mirrors\n"
        "git_timeout_seconds=30\n"
        "guard_timeout_seconds=10\n"
        "allow.agents/shutdown.py=Restores the original unit worktree.\n"
        "allow.bevy_migration_plan/bevy_migration_ensure_repo.sh=Clones external upstream at a version, not a copy of our work.\n"
        "allow.copies/copies.py=The one implementation of standing gate checkouts.\n"
        "allow.lib/build_folders.py=The one build folder maker; it makes numbered copy checkouts (build-folders D7).\n"
        "allow.production/add_unit.py=Creates the original unit worktree.\n"
        "allow.style/add_style.py=Creates a unit's original checkout, like add_unit.py.\n"
        "allow.worktree/make_worktree.sh=Makes an original work worktree, not a build copy.\n"
        "allow.worktree/worktrees.py=Makes the original work worktree for make_worktree.sh and records it.\n"
        "owner.nightly=nightly\n"
        "owner.style=style\n"
        "owner.verify=verify\n"
    ),
    "design_roles.conf": (
        "host=natedev\n"
        "new_open=true\n"
    ),
    "dev_shell.conf": (
        "timeout_s=30\n"
        "cache=.local/state/build-target/shells\n"
        "selector=default\n"
    ),
    "direct.conf": (
        "claude_worker_register_wait_secs=30\n"
        "worker_first_turn_seconds=30\n"
        "worker_settle_seconds=30\n"
        "worker_compact_seconds=30\n"
        "pane_agent_start_seconds=30\n"
        "worker_publish_lock_seconds=15\n"
        "verify_result_env_names=NO_COLOR CLICOLOR CLICOLOR_FORCE FORCE_COLOR CI TZ LANG LC_ALL LC_COLLATE LC_CTYPE LC_MESSAGES LC_MONETARY LC_NUMERIC LC_TIME LC_ADDRESS LC_IDENTIFICATION LC_MEASUREMENT LC_NAME LC_PAPER LC_TELEPHONE\n"
        "verify_result_env_prefixes=HANA_ WGPU_ BEVY_ INSTA_ TRACE_\n"
        "verify_test_fixed_env=TERM=xterm-256color COLORTERM=truecolor TERM_PROGRAM=verify COLUMNS=80 LINES=24\n"
        "worker_first_turn_text=Reply with ready. Do not use tools.\n"
    ),
    "disks.conf": (
        "measure.timeout_seconds=30\n"
        "output_folder=~/.local/share/review-links/ysbjmg\n"
        "drives=/\n"
        "drives.natedev=/build /\n"
        "name./build=Build drive\n"
        "name./=System drive\n"
        "measure.memory_max=2G\n"
        "cleanup.dead.natedev=/build/p-9om5yz3a, /build/p-_5sb323i, /build/p-f0k3fxl8, /build/p-hlvomrad, /build/p-n_s_43bh, /build/p-nbppoc1y, /build/p-z1w_2_l_, ~/worktrees/gates, /tmp/claude/p34-merge-13b549f57c, ~/port-gate-tree*, ~/.cache/trunk_catalyst/target, ~/.cache/trunk_p175/target, ~/.local/state/tile-deploy31/target, ~/.local/state/tile-deploy-main/target, ~/.local/state/tile-p49/target, ~/.local/state/tile-p43/discovery-red-src/target, ~/rust/.saved-target-*, ~/worktrees/**/.saved-target-*\n"
        "cleanup.dead.mac=~/tmp/cargo-liner-phase-verify/target, ~/worktrees/claude-prioritize-index-refresh, ~/build/cargo/claude_commands-slot1\n"
        "cleanup.list_only.natedev=/build/sccache\n"
        "cleanup.list_only_reason.natedev=shared tool cache\n"
        "cleanup.list_only.mac=~/build/slot\n"
        "cleanup.list_only_reason.mac=bob's hand step\n"
    ),
    "fast_track.conf": (
        "check_time_limit_seconds=30\n"
        "fetch_lock_wait_seconds=0.5\n"
        "refused_paths=settings.json scripts/hooks/* scripts/lib/py .local/state/staff/staff.json **/staff.json scripts/production/staff.py scripts/production/staff_sources.py scripts/production/production_lifecycle.py scripts/production/add_unit.py scripts/production/add_showrunner.py scripts/production/promote_showrunner.py scripts/production/showrunner_parent.py scripts/production/staff_move.py scripts/production/transfer_unit.py scripts/production/rename*.py scripts/production/unit_move.py scripts/accounts/moves.py scripts/accounts/next_moves.py scripts/accounts/accounts.py scripts/agents/*.py scripts/production/gate.py scripts/production/merge_checkpoint.py scripts/direct/verify.sh scripts/production/build_hold.py scripts/production/fast_track.py config/fast_track.conf\n"
    ),
    "gate.conf": (
        "landing_branches=main builds natedev sdlc\n"
        "nightly_result_push=on\n"
        "type_checker_heap_mib=6144\n"
        "scan_roots=build_queue/test_queue_evidence.py:scripts/build_queue build_queue/test_queue_evidence.py:scripts/lint build_queue/test_queue_evidence.py:config build_queue/test_queue_place.py:scripts/build_queue build_queue/test_queue_place.py:scripts/lint build_queue/test_queue_place.py:config exclude/test_exclude.py:scripts/exclude feature_log/test_feature_log.py:scripts/feature_log feature_log/test_inventory.py:scripts/feature_log hooks/test_push_gate.py:scripts/hooks hooks/test_push_gate.py:scripts/notify issue_score/test_experiment.py:scripts/issue_score issue_score/test_score_issues.py:scripts/issue_score maintenance/test_vault_commit.py:scripts/maintenance message/test_install_codex_agents.py:scripts/message message/test_install_codex_agents.py:codex new_rust_project/test_rust_generate.py:scripts/new_rust_project new_rust_project/test_rust_generate.py:templates review_links/test_review_link.py:scripts/review_links review_links/test_review_link.py:config usage/test_collect_mac.py:scripts/usage aws_target/test_admin_secrets.py:scripts/aws_target aws_target/test_admin_secrets.py:config aws_target/test_box.py:scripts/aws_target aws_target/test_box.py:config build_hold/test_hold_enforcer.py:scripts/build_hold build_hold/test_hold_enforcer.py:scripts/agents build_hold/test_hold_enforcer.py:scripts/direct build_hold/test_hold_enforcer.py:scripts/production build_hold/test_target_hold.py:scripts/build_hold build_hold/test_target_hold.py:scripts/mac_test build_hold/test_target_hold.py:scripts/build_targets build_hold/test_target_hold.py:config mac_test/test_target_state.py:scripts/mac_test mac_test/test_target_state.py:scripts/build_targets mac_test/test_target_state.py:config message/test_postmaster.py:scripts/message message/test_postmaster.py:config aws_target/test_cloud_gate.py:scripts/aws_target aws_target/test_cloud_gate.py:config notify/test_push_texts.py:scripts/notify notify/test_push_texts.py:scripts/message production/test_merge_checkpoint_batch.py:scripts/production production/test_merge_checkpoint_batch.py:scripts/style issue_score/test_experiment.py:config/issue_score.conf issue_score/test_score_issues.py:config/issue_score.conf maintenance/test_vault_commit.py:config/agent_notes.conf review_links/test_review_link.py:scripts/lib/py usage/test_collect_mac.py:scripts/lib/py\n"
        "live_state_checks=scripts.build_queue.admission_service\n"
    ),
    "hana_aws.conf": (
        "host=aws-hana\n"
        "execution_transport=hana-control\n"
        "kinds=check,lint\n"
        "guard_grace_seconds=30\n"
        "mount_timeout_seconds=15\n"
        "stop_poll_seconds=10\n"
        "control_poll_seconds=1\n"
        "start_timeout_seconds=30\n"
        "controller_tick_timeout_s=30\n"
        "aws_timeout_s=10\n"
        "stop_wait_timeout_s=30\n"
        "setup_idle_wait_timeout_s=30\n"
        "intent_lookup_timeout_s=30\n"
        "image_upload_timeout_s=60\n"
        "image_wait_interval_s=10\n"
        "source_download_timeout_s=30\n"
        "source_upload_timeout_s=30\n"
        "result_transfer_timeout_s=30\n"
        "source_git_timeout_s=30\n"
        "ami_id=\n"
        "ami_owner_id=\n"
        "availability_zone=us-east-2c\n"
        "execution_shell=ci\n"
        "fallback_instance_types=c7a.4xlarge,m7i.4xlarge,m6a.4xlarge\n"
        "image_upload_tool=/etc/nixos#nixosConfigurations.aws-hana.pkgs.coldsnap\n"
        "instance_type=m7a.4xlarge\n"
        "region=us-east-2\n"
        "repository_identity=https://github.com/hanallc/hana\n"
        "source_allowed_environment=RUSTFLAGS RUSTDOCFLAGS CARGO_INCREMENTAL RUST_BACKTRACE\n"
        "source_allowed_ignored=target/ .direnv/ __pycache__/ **/__pycache__/ .claude/settings.local.json .unit.toml\n"
        "source_forbidden_paths=.claude/settings.local.json .direnv/ .aws/ .env .env.* **/.env **/.env.* *.pem **/*.pem *.key **/*.key\n"
        "stack_name=hana-build\n"
        "subnet_id=\n"
        "vpc_id=\n"
    ),
    "hana_instances.conf": "stop_grace_seconds=5\n",
    "hana_instances.conf": (
        "exempt_ports=15702,15761\n"
    ),
    "hana_shot.conf": (
        "call_timeout_seconds=10.0\n"
        "capture_timeout_seconds=30.0\n"
        "copy_timeout_seconds=30.0\n"
        "git_timeout_seconds=5\n"
        "signal_grace_seconds=2\n"
        "setup_seconds=5.0\n"
        "ready_seconds=30.0\n"
        "warm_seconds=30.0\n"
        "git_status_seconds=3\n"
        "port_probe_seconds=0.5\n"
        "poll_seconds=0.1\n"
        "shutdown_call_seconds=5\n"
        "shutdown_seconds=20\n"
        "host=127.0.0.1\n"
    ),
    "issue_score.conf": (
        "request_timeout=30\n"
        "vault_root=~/rust/hanadocs\n"
        "style_rules_root=~/rust/nate_style\n"
        "model=jev-1.14.0\n"
        "endpoint=https://api.typesafe.ai/v1/systemone\n"
        "spend_ledger=~/.local/state/issue-score/spend.jsonl\n"
        "state_dir=~/.local/state/issue-score\n"
    ),
    "lint.conf": (
        "recent_minutes=60\n"
        "sweep_sender_timeout_seconds=30\n"
        "sweep_history_timeout_seconds=30\n"
        "sweep_floor_skip=.git node_modules\n"
        "sweep_message_path_widths=256 128 96 72 56 40 24 16\n"
        "mend=on\n"
        "style_review=on\n"
        "clippy=on\n"
        "doc=on\n"
        "fmt=on\n"
        "sweep=off\n"
        "folder_state_dir=~/.local/state/folder-sweep\n"
        "sweep_floor_roots=~/rust ~/.local/state ~/.cache /tmp\n"
        "sweep_ci_targets=/build/hana/ci/1 /build/hana/ci/2\n"
    ),
    "live_settings.conf": (
        "mac_wake_probe_seconds=5\n"
        "readers=accounts:quota\n"
    ),
    "mac_gate.conf": (
        "placement_check_timeout_seconds=10\n"
        "placement_recheck_seconds=15\n"
        "terminate_grace_seconds=3\n"
        "admission_client_command=~/.claude/scripts/lib/py ~/.claude/scripts/build_queue/admission_client.py\n"
        "placement_check_command=ssh -o BatchMode=yes -o ConnectTimeout=6 natedev '~/.claude/scripts/lib/py ~/.claude/scripts/build_queue/admission_client.py placement-status'\n"
    ),
    "mac_linux.conf": (
        "guest.user=gate-runner\n"
        "ssh.hops=mac linux-guest\n"
    ),
    "mac_test.conf": (
        "host=mac\n"
        "ci_repo=hanallc/hana\n"
        "ci_variable=MACOS_CI\n"
        "ci_workflow=ci.yml\n"
        "ci_job=macOS: Compile and Test\n"
        "linux_only.hana=hana_video,hana_clerestory\n"
        "offload_exclude..claude=doc\n"
        "connect_timeout_s=6\n"
        "probe_timeout_s=15\n"
        "floor_sweep_timeout_s=30\n"
        "gh_timeout_s=30\n"
        "leftover_timeout_s=10\n"
        "send_timeout_s=30\n"
        "claim_poll_seconds=5\n"
        "mirror_root=~/fixture-mirrors\n"
        "linux_only.bevy_brp=\n"
        "linux_only.cargo-liner=\n"
        "linux_only..claude=\n"
        "mac_skip.hana=test(world_panel_words_match_drawn_pixels)\n"
        "sweep_floor_roots=/tmp ~/rust ~/fixture-mirrors\n"
    ),
    "machines.conf": (
        "aliases=natedev mac\n"
        "natedev.platform=linux\n"
        "natedev.hosts=natedev\n"
        "mac.platform=darwin\n"
        "mac.hosts=Nates-MacBook-Pro-2023\n"
    ),
    "merge_checkpoint.conf": "mac_pull_retry_seconds=2\n",
    "memory_feed.conf": (
        "remote_memory_light=626a78\n"
        "output_folder=~/.local/share/review-links/h7uj5c\n"
        "stevie_program=/run/current-system/sw/bin/stevie\n"
        "remote_memory_dark=a0a8b6\n"
        "machine_natedev_light=6243a6\n"
        "machine_natedev_dark=bba0ef\n"
        "machine_mac_light=526b13\n"
        "machine_mac_dark=b5ca72\n"
        "machine_aws_dark=dbaa7d\n"
    ),
    "models.conf": (
        "[assignments]\n"
        "direct=codex\n"
        "cli=codex\n"
        "production=claude\n"
        "design_roles=codex\n\n"
        "[producer_defaults]\n"
        "model=claude:fable:high\n\n"
        "[compact_windows]\n"
        "producer=300000\n\n"
        "[production.claude]\n"
        "director=opus:xhigh\n"
        "showrunner=opus:high\n\n"
        "[production.codex]\n\n"
        "[design_roles.codex]\n"
        "designer=astra:xhigh\n"
        "reviewer=astra:xhigh\n\n"
        "[direct.codex]\n"
        "impl=sol:high\n"
        "test=sol:high\n"
        "fix=sol:high\n"
        "review=sol:high\n\n"
        "[codex.agents]\n"
        "gpt-6.1-sol=low,medium,high,xhigh,max,ultra\n"
        "gpt-6-astra=low,medium,high,xhigh,max,ultra\n"
        "gpt-6.1-terra=low,medium,high,xhigh,max,ultra\n"
        "gpt-6-sol=low,medium,high,xhigh,max,ultra\n"
        "gpt-6-luna=low,medium,high,xhigh,max\n"
        "gpt-5.6-sol=low,medium,high,xhigh,max,ultra\n"
        "gpt-5.6-terra=low,medium,high,xhigh,max,ultra\n"
        "gpt-5.6-luna=low,medium,high,xhigh,max\n"
        "gpt-6.2-sol=low,medium,high,xhigh,max,ultra\n"
        "gpt-6.2-astra=low,medium,high,xhigh,max,ultra\n\n"
        "[codex.families]\n"
        "astra=gpt-6.2-astra\n"
        "luna=gpt-6-luna\n"
        "sol=gpt-6.2-sol\n"
        "terra=gpt-6.1-terra\n\n"
        "[claude.agents]\n"
        "fable=low,medium,high,xhigh,max\n"
        "opus=low,medium,high,xhigh,max\n"
        "sonnet=low,medium,high,xhigh,max\n"
        "haiku=low,medium,high,xhigh,max\n\n"
        "[claude.families]\n\n"
        "[claude.context]\n"
        "default=200k\n"
        "mythos=5:1m\n\n"
        "[producer_creations]\n"
    ),
    "nightly_review.conf": (
        "state_folder=nightly-review\n"
        "note_path=~/rust/hanadocs/nightly improvement list.md\n"
        "state_directory=~/.local/state\n"
    ),
    "nix_env.conf": (
        "command_timeout_seconds=30\n"
        "trusted_home_prefix=.claude\n"
        "trusted_home_folders=rust worktrees\n"
    ),
    "notify.conf": "review_timeout_seconds=30\n",
    "postmaster.conf": (
        "wait_seconds=3.0\n"
        "claim_grace_seconds=15.0\n"
        "poll_seconds=0.05\n"
    ),
    "producer_map.conf": (
        "51505394-82db-43d3-a528-136f4ee38d7a=a898cb38-dbac-4751-b72b-d0b14ab9c38d\n"
        "439f9cfc-4aef-41ce-931a-c7abac39327e=920b0a64-6eee-479e-8c07-e03e4dcd4ef6\n"
        "96b016bf-87cf-4a19-af7a-77425852c2e2=01a19d07-c162-7b43-bb48-3ee6c913b3f0\n"
        "20b0427d-945b-4c40-bb24-a6bec83dd648=01a18dbb-7e8f-7641-b3dd-bb2071ab9d7a\n"
        "b6374931-fe3a-4f6d-96b7-ad20415a8346=920b0a64-6eee-479e-8c07-e03e4dcd4ef6\n"
        "450ac99b-caed-49ba-8c6f-29016df421ab=01a18dbb-7e8f-7641-b3dd-bb2071ab9d7a\n"
        "49511209-add0-40d2-8c53-bca664aaa852=01a18dbb-7e8f-7641-b3dd-bb2071ab9d7a\n"
        "e404d92e-8cc6-4714-952f-528c8de5cb7c=01a18dbb-7e8f-7641-b3dd-bb2071ab9d7a\n"
        "e46c8ba2-9fde-4b71-b1ee-c1d87ad1f850=01a18dbb-7e8f-7641-b3dd-bb2071ab9d7a\n"
    ),
    "production.conf": (
        "retire_term_wait_seconds=10\n"
        "retire_command_timeout_seconds=30\n"
        "mac_run_example_seconds=20\n"
        "mac_run_status_grace_seconds=30\n"
        "mac_run_poll_seconds=1\n"
        "smoke_ready_seconds=30\n"
        "smoke_exit_seconds=30\n"
        "smoke_connect_seconds=1\n"
        "smoke_call_seconds=5\n"
        "smoke_signal_grace_seconds=2\n"
        "smoke_poll_seconds=1\n"
        "rename_live_wait_seconds=30\n"
        "rename_run_stop_wait_seconds=30\n"
        "rename_poll_seconds=1\n"
        "rename_command_timeout_seconds=30\n"
        "units_census_seconds=10\n"
        "units_table_width_read_milliseconds=50\n"
        "unit_anomalies_to=sdlc\n"
        "mac_run_host=natemccoy@mac\n"
        "mac_run_log=/tmp/mac_run_hana.log\n"
        "mac_run_launch=/tmp/mac_run_hana.command\n"
        "mac_run_status=/tmp/mac_run_hana.status\n"
        "mac_run_bundle=/tmp/mac_run.bundle\n"
        "mac_run_example_log_prefix=/tmp/mac_run_\n"
        "mac_run_source=~/rust/hana\n"
        "mac_run_examples=hana_diegetic typography;hana_diegetic units;hana_diegetic widgets;hana_diegetic diegetic_text_stress;hana_conduit playground;hana_lagrange showcase fit_overlay;hana_liminal all_modes;hana_valence staggered_unfold;hana_mimesis_tools show_beam\n"
    ),
    "rca.conf": "send_seconds=30\n",
    "review_links.conf": (
        "page_request_timeout_seconds=15\n"
        "tailscale_timeout_seconds=10\n"
        "review_attachments_root=review-attachments\n"
        "unrouted_alert_recipient=natedev\n"
        "changes_first_root=natedev\n"
        "later_week_day=Monday\n"
        "operator_login=local-node-owner\n"
        "later_morning=09:00\n"
        "later_week_time=09:00\n"
        "studio_avatar_root=~/rust/hanadocs/morty/mockups/studio/avatars\n"
        "later_evening=18:00\n"
        "later_evening_until=17:00\n"
    ),
    "scratch.conf": (
        "removal_remote_timeout_seconds=30\n"
        "repo_skip=target node_modules .git\n"
        "holds_file=~/.local/state/scratch/holds.json\n"
    ),
    "send.conf": (
        "waits_review_seconds=30\n"
        "delivery_timeout=30\n"
        "kill_grace=10\n"
        "user_cancel_timeout=30\n"
        "check_timeout=20\n"
        "caller_margin_seconds=15\n"
        "remote_transport_seconds=30\n"
        "failed_lookup_owners=aws-spending-guard=builds\n"
        "producer_batch_minutes=15\n"
    ),
    "send_repeat_guard.conf": (
        "notice_timeout_seconds=15\n"
        "drain_timeout_seconds=30\n"
    ),
    "set_model.conf": (
        "default_effort=high\n"
    ),
    "settings.conf": (
        "local_key_notice_to=natedev\n"
    ),
    "session_retries.conf": _SESSION_RETRIES_FIXTURE,
    "showrunners.conf": (
        "faults_to=96b016bf-87cf-4a19-af7a-77425852c2e2\n"
        "token_expiry.lead_days=30 7\n"
        "token_expiry.hana_linux_runners.ends=2027-11-22\n"
        "token_expiry.hana_macos_runner_query.ends=2027-11-22\n"
        "mac_token.account=claude2\n"
        "mac_token.gpg_recipient=7E1AAF076B73678BCD8FB72C633FE655092420F1\n"
        "always=96b016bf-87cf-4a19-af7a-77425852c2e2\n"
    ),
    "shutdown.conf": (
        "stop_grace_seconds=2\n"
        "kill_grace_seconds=5\n"
        "move_stop_margin_seconds=3\n"
        "start_seconds=20\n"
        "opening_prompt_seconds=30\n"
        "stay_seconds=10\n"
        "own_pane_shell_seconds=30\n"
        "resume_check_seconds=30\n"
        "resume_check_interval_seconds=5\n"
        "reboot_log_folder=reboot\n"
    ),
    "staff.conf": (
        "producer_workspace=producers\n"
        "producer_folder_root=~/rust/hanadocs\n"
    ),
    "stall_watch.conf": (
        "sender_batch_seconds=30\n"
        "sender_cleanup_seconds=2\n"
        "delivery_reserve_seconds=10\n"
        "login_limit_pattern=Login reached its time limit\n"
        "paused_status_pattern=\\bpaus(?:e[ds]?|ing)\\b\n"
        "external_wait_pattern=\\b(?:wait(?:ing)?|held|holding|blocked)\\b.*?\\b(?:on|for)\\s+(?:the\\s+)?(?P<owner>.+)\n"
        "external_owner_pattern=^(?:(?:showrunner|user|owner|someone|somebody|session)|unit(?!\\s+tests?\\b)|(?:another|other|a)\\s+(?:unit|session)|[\\w.-]+-unit|(?:session|codex):[\\w-]+(?:\\.[\\w-]+)*)(?![\\w-]|\\.\\w)\n"
        "holding_party_pattern=(?<![\\w-])(?<!\\w\\.)(?:(?:showrunner|user|you|your)|(?:another|other|a)\\s+(?:unit|session)|[\\w.-]+-unit|(?:session|codex):[\\w-]+(?:\\.[\\w-]+)*)(?![\\w-]|\\.\\w)\n"
    ),
    "state_backup.conf": (
        "source.folder=~/.local/state/build-targets/aws\n"
        "include.patterns=cost-ledger.json cloud-gate-launches.jsonl deployment.json gate-deployment.json regional-stacks.json routing.json go-live.json controller.json builder-removal.json gate-region-times.json hours-gap-notices.json spot-price-days.json hana/setup.json hana/image.json hana/lifecycle.json release-evidence/** affinity/** charges/*.json gate-trial-*.json gate-trial-*.txt paired-trials/** hana/executions/**\n"
        "exclude.patterns=paired-trials/*/*/launch.json hana/executions/*.json hana/provider/** **/*.lock *.lock **/*.log *.log up gate-up unreachable_until\n"
        "mac.folder=~/backups/natedev/aws-state\n"
    ),
    "statusline.conf": (
        "rebuild.eval_timeout=30\n"
        "role.showrunner=#a379fd\n"
        "role.unit-director=#ffaf02\n"
        "role.producer=#90fe42\n"
        "role.astra-designer=mauve\n"
        "role.astra-reviewer=bright-green\n"
        "role.worker=#ff9898\n"
        "account.claude1=#53d5fd\n"
        "account.claude2=#d64fff\n"
        "account.claude3=#ffc800\n"
        "account.claude4=#ff8700\n"
        "account.codex1=#90fe00\n"
        "account.codex2=#3aa0ff\n"
        "account.claude5=#fe4b42\n"
        "background.codex-pair=#7896ff\n"
        "model.claude-opus-5-5=#e08a5c\n"
        "model.claude-fable-5-1=#c99cff\n"
        "model.gpt-6.2-sol=#4fb3ff\n"
        "model.gpt-6.2-astra=#3ddc97\n"
        "counts.questions=bright-red\n"
        "counts.changes=bright-cyan\n"
        "counts.efficiency=bright-green\n"
        "counts.proposals=purple\n"
        "counts.adhoc_items=pink\n"
        "level.ok=bright-green\n"
        "level.warn=bright-yellow\n"
        "level.alarm=bright-red\n"
        "rebuild.repo=/etc/nixos\n"
        "rebuild.cwd.natedev=/etc/nixos\n"
        "rebuild.cwd.mac=~/nixos\n"
        "rebuild.ref=main\n"
        "rebuild.natedev=natedev\n"
        "rebuild.mac=MacBook-Pro\n"
        "rebuild.ssh=mac\n"
        "rebuild.cache=~/.local/state/showrunner/rebuilds\n"
        "rebuild.generations=~/.local/state/rebuild/generations.log\n"
        "account.claude6=#beffdb\n"
    ),
    "style_reader.conf": (
        "reader=rust\n"
        "selection=python\n"
        "membership=python\n"
        "minimum_version=0.1.0\n"
    ),
    "test_times.conf": (
        "module_cost_stage_timeout_s=60\n"
        "module_cost_leftover_s=2\n"
        "slowest.claude_commands.showrunner=builds\n"
        "slowest.claude_commands.aws_checkout=/var/lib/gate-trial/repo\n"
        "coverage_leaf_programs=git\n"
    ),
    "user_zone.conf": (
        "zone=America/New_York\n"
    ),
}


def shifted_number(setting: FixtureSetting, decimal: NumberReader) -> str:
    directive, _, bounds = setting.limit.partition(":")
    low_text, separator, high_text = bounds.strip().partition("..")
    if not separator or directive not in ("# whole", "# range"):
        return setting.value
    try:
        if directive == "# whole":
            if any(re.fullmatch(r"[+-]?[0-9]+", text.strip()) is None
                   for text in (setting.value, low_text, high_text) if text.strip()):
                return setting.value
            whole = int(setting.value)
            low_whole = int(low_text) if low_text.strip() else None
            high_whole = int(high_text) if high_text.strip() else None
            if ((low_whole is not None and whole < low_whole)
                    or (high_whole is not None and whole > high_whole)):
                return setting.value
            if high_whole is None or whole < high_whole:
                return str(whole + 1)
            return str(whole - 1) if low_whole is None or whole > low_whole else setting.value

        number = decimal(setting.value)
        low = decimal(low_text) if low_text.strip() else None
        high = decimal(high_text) if high_text.strip() else None

        def usable(candidate: Decimal) -> bool:
            return (math.isfinite(float(candidate)) and float(candidate) != float(number)
                    and (low is None or candidate >= low) and (high is None or candidate <= high))

        if (low is not None and number < low) or (high is not None and number > high):
            return setting.value
        step = abs(number) / 4 if number else Decimal(1)
        preferred = number * Decimal("1.25") if number else step
        if usable(preferred):
            return str(preferred)
        toward_low = (low + number) / 2 if low is not None else number - step
        if usable(toward_low):
            return str(toward_low)
        if high is not None:
            toward_high = (high + number) / 2
            if usable(toward_high):
                return str(toward_high)
        for endpoint in (low, high):
            if endpoint is not None and usable(endpoint):
                return str(endpoint)
        for direction in (-math.inf, math.inf):
            adjacent = math.nextafter(float(number), direction)
            if not math.isfinite(adjacent):
                continue
            candidate = Decimal.from_float(adjacent)
            if usable(candidate):
                return str(candidate)
        return setting.value
    except (DecimalException, ValueError):
        return setting.value


@lru_cache(maxsize=128)
def shifted_config_lines(source: str, settings: SettingsReader, decimal: NumberReader) -> tuple[str, ...]:
    """Shift the committed values and mark their original values."""
    lines = source.splitlines()
    marked_lines = {shift.line for shift in conf_reads.shifted_values(source)}
    changes = {setting.line: (setting, shifted_number(setting, decimal))
               for setting in settings(source).values() if setting.line not in marked_lines}
    result: list[str] = []
    for index, line in enumerate(lines):
        change = changes.get(index)
        if change is not None:
            setting, value = change
            if value != setting.value:
                result.insert(len(result) - 1, f"{conf_reads.SHIFT_MARK}{setting.value} {value}")
                prefix, separator, suffix = line.partition("=")
                start = len(suffix) - len(suffix.lstrip())
                line = prefix + separator + suffix[:start] + value + suffix[start + len(setting.value):]
        result.append(line)
    return tuple(result)


LIMIT_PREFIXES = ("# whole:", "# range:", "# one of:")


@lru_cache(maxsize=128)
def _fixture_template_lines(text: str, fixture_keys: frozenset[str], settings: SettingsReader,
                            decimal: NumberReader) -> tuple[str, ...]:
    # Omit unpinned words so a required read reports a missing key before main.
    # A read with a fallback uses that fallback.
    # Git recovery reads only the fixture path's history, if it has any.
    lines = text.splitlines()
    omitted: set[int] = set()
    replaced: set[str] = set()
    for index, line in enumerate(lines):
        if "=" not in line:
            continue
        for key, setting in settings(line).items():
            if key in fixture_keys and key not in replaced:
                replaced.add(key)
                continue
            try:
                _ = decimal(setting.value)
            except ValueError:
                omitted.add(index)
                if index and lines[index - 1].strip().startswith(LIMIT_PREFIXES):
                    omitted.add(index - 1)
    source = "\n".join(line for index, line in enumerate(lines) if index not in omitted)
    return shifted_config_lines(source, settings, decimal)


def config_lines(filename: str, text: str, existing: str = "", overrides: str = "", *,
                 settings: SettingsReader, decimal: NumberReader, explicit: bool = False) -> list[str]:
    """Shift inherited numbers and keep explicit fixture settings."""
    defaults = "" if explicit else TEST_CONFIG_DEFAULTS.get(filename, "")
    if filename == "models.conf" and not explicit:
        from scripts.lib import registry_rows

        # Use fixture settings for the model registry. Match each row by section and key.
        for layer in (existing, overrides):
            if layer:
                edits = [registry_rows.RowChange(row.section, row.key, row.line)
                         for row in registry_rows.rows(layer).values()]
                defaults = registry_rows.replay(defaults, edits, False)
        return defaults.splitlines()
    return list(_config_lines(text, defaults, existing, overrides, settings, decimal, explicit))


# Each setUp merges the same layers again, so a repeated merge returns the kept lines.
# The key holds only strings, a flag and the two module-level readers, so no caller can change a cached input.
@lru_cache(maxsize=256)
def _config_lines(text: str, defaults: str, existing: str, overrides: str, settings: SettingsReader,
                  decimal: NumberReader, explicit: bool) -> tuple[str, ...]:
    if explicit:
        lines = text.splitlines()
    else:
        fixture_keys = frozenset(settings("\n".join((defaults, existing, overrides))))
        lines = list(_fixture_template_lines(text, fixture_keys, settings, decimal))
    # One key for each line, kept in step with the lines, so each search is one list scan.
    line_keys = [_line_key(line) for line in lines]
    for layer, keep_shifts in ((defaults, False), (existing, True), (overrides, False)):
        previous = before_limit = ""
        for raw in layer.splitlines():
            limit = previous if previous.startswith(LIMIT_PREFIXES) else ""
            mark = before_limit if keep_shifts and limit else ""
            before_limit, previous = previous, raw.strip()
            key, separator, value = raw.partition("=")
            if not separator or key.lstrip().startswith("#"):
                continue
            key = key.strip()
            if mark and not conf_reads.shifted_original(mark, re.split(r"\s+#", value, maxsplit=1)[0].strip()):
                mark = ""
            try:
                index = line_keys.index(key)
            except ValueError:
                added = [part for part in (mark, limit, raw) if part]
                lines.extend(added)
                line_keys.extend(map(_line_key, added))
                continue
            start = index
            if index and lines[index - 1].strip().startswith(LIMIT_PREFIXES):
                start -= 1
                limit = limit or lines[start]
                if start and lines[start - 1].startswith(conf_reads.SHIFT_MARK):
                    start -= 1
            replaced = [part for part in (mark, limit, f"{key}={value}") if part]
            lines[start:index + 1] = replaced
            line_keys[start:index + 1] = map(_line_key, replaced)
    return tuple(lines)


def _line_key(line: str) -> str:
    return line.partition("=")[0].strip()
