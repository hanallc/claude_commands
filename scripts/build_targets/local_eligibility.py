"""Read local target eligibility."""

from pathlib import Path

from scripts.build_targets import target_config
from scripts.build_targets.target_config import EligibleTarget, ExcludedTarget, LocalTarget


def local_command_eligibility(target: LocalTarget, repo_root: Path) -> EligibleTarget | ExcludedTarget:
    from scripts.mac_test import eligibility

    registry = target_config.read_registry()
    if not target_config.target_enabled(registry, target.name):
        return ExcludedTarget(target, "off")
    repository = eligibility.repository_identity(repo_root)
    if isinstance(repository, eligibility.KnownRepository) and isinstance(target_config.lane_limit(
            registry, target.name, repository.policy_name), target_config.ClosedLane):
        return ExcludedTarget(target, "repo")
    return EligibleTarget(target)
