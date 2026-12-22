"""Hash the admission sources without importing admission code."""
from __future__ import annotations

import os
from pathlib import Path
import sys

from scripts.lib.code_version import source_version


ADMISSION_CODE_PATHS = (
    "direct/verify.sh", "lint/invoke.sh", "hooks/pre-tool-use-brp-launch-gate.sh",
    "production/gate.py", "lint/memory_gate.sh", "lint/memory_admit.py",
    "build_queue/admission_code.py", "build_queue/admission_client.py", "build_queue/admission_protocol.py", "build_queue/admission_wire.py",
    "build_queue/admission_jobs.py", "mac_test/command_capture.py",
    "build_queue/system_clock.py", "build_queue/admission_records.py", "build_queue/step_estimator.py",
    "build_queue/admission_service.py", "build_queue/admission_state.py", "build_queue/admission_alerts.py", "build_queue/queue_place.py", "build_queue/placement.py",
    "build_queue/execution_identity.py",
    "aws_target/config.py", "aws_target/hana_placement.py", "aws_target/hana_placement_adapter.py", "build_targets/target_config.py", "build_targets/build_targets.py",
    "build_targets/execution_transport.py",
    "build_queue/scope_activity.py", "build_queue/queue_snapshot.py", "build_queue/progress_profile.py", "build_queue/snapshot_codec.py",
    "build_queue/memory_trace.py",
    "lib/suite_runners.py", "lib/build_steps.py", "lib/boot_identity.py", "lib/inotify.py", "lib/conf.py", "lib/atomic_file.py", "lib/test_phase.py",
    "lib/code_version.py",
    "lint/build_shape.py", "buildlog/store.py", "buildlog/record.py", "buildlog/repository.py", "buildlog/parse.py",
)


RELOAD_SOURCE_SUFFIX = ".py"


def admission_code_version(scripts: Path | None = None) -> str:
    root = scripts if scripts is not None else Path(__file__).resolve().parents[1]
    return source_version(root, ADMISSION_CODE_PATHS)


def caller_code_version() -> str:
    """The code version a caller sends: the one its run started with, else the code on disk now."""
    return os.environ.get("BUILDLOG_ADMISSION_CODE_VERSION") or admission_code_version()


def reload_source_version(root: Path) -> str:
    """Hash the Python source files that the watch can see."""
    paths = sorted(str(path.relative_to(root)) for path in root.rglob(f"*{RELOAD_SOURCE_SUFFIX}") if path.is_file())
    return source_version(root, paths)


if __name__ == "__main__":
    version = admission_code_version()
    if not version:
        sys.exit("admission code is unavailable")
    print(version)
