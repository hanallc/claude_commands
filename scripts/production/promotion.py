"""Verify the production's exact CI verdict before publishing main."""

from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple, cast

from scripts.lib import code_pin, land_main, live_settings, main_publish, main_push_lock
from scripts.lib.atomic_file import write_text_atomic
from scripts.production import checkpoint_gate, integration_push, production_doc, session_staff, staff, unit_lookup
from scripts.production.integration_push import PushCommand
from scripts.production.production_names import CARGO_LINER_PRODUCTION


CI_WORKFLOW_DIRECTORY = ".github/workflows"


@dataclass(frozen=True)
class CollectedCi:
    document: Path


@dataclass(frozen=True)
class LifecycleCi:
    document: Path
    verdict: str


@dataclass(frozen=True)
class LifecycleNoCi:
    document: Path


@dataclass(frozen=True)
class FastTrackInstall:
    """Install a fast-track commit after its separate gate published it."""


type PromotionApproval = CollectedCi | LifecycleCi | LifecycleNoCi | FastTrackInstall


@dataclass(frozen=True)
class MainInstallation:
    checkout: Path
    advance: Callable[[], None]


@dataclass(frozen=True)
class ApprovedPromotion:
    """The exact commit that this operation permits at each destination."""

    sha: str

    def install(self, checkout: Path, expected_head: str) -> None:
        # The steps after a promotion must not import new modules beside old ones.
        _ = code_pin.pin_before_move(checkout)
        main_publish.install_live_checkout(checkout, self.sha, fast_forward=True, expected_head=expected_head)

    def land(self, checkout: Path, *, installation: MainInstallation | None = None) -> land_main.Landed:
        advance = installation.advance if installation else None
        if (installation and installation.checkout == checkout) or git(checkout, "rev-parse", "HEAD") == self.sha:
            return land_main.land(checkout, self.sha, install_checkout=advance)
        return land_main.run_in_hook_checkout(checkout, self.sha, lambda exact: land_main.land(
            exact, self.sha, retry_source=checkout, install_checkout=advance))


@dataclass(frozen=True)
class PublishedMain:
    """The approved commit and the result of publication to main."""

    sha: str


def stop(step: str, error: integration_push.PushStop) -> checkpoint_gate.Stop:
    return checkpoint_gate.Stop(step, error.state, error.detail, error.message)


def git(checkout: Path, *arguments: str) -> str:
    try:
        return integration_push.git(checkout, *arguments)
    except integration_push.PushStop as error:
        raise stop("promote", error) from error


def ci_workflow_paths(source: Path, tip: str) -> list[str]:
    listing = git(source, "ls-tree", "--full-tree", "-z", tip, "--", f"{CI_WORKFLOW_DIRECTORY}/")
    workflows: list[str] = []
    for entry in listing.split("\0"):
        metadata, _, path = entry.partition("\t")
        if path.endswith((".yml", ".yaml")) and metadata.split()[1] == "blob":
            workflows.append(path)
    return workflows


def require_approval(source: Path, branch: str, tip: str, approval: PromotionApproval) -> None:
    if isinstance(approval, FastTrackInstall):
        return
    document = approval.document
    try:
        owner = unit_lookup.doc_owner(document, staff.snapshot())
        if not isinstance(owner.doc, staff.LiveDoc):
            raise production_doc.Refusal(f"{document}: expected a live production document")
        paths = production_doc.resolve_production_paths(document)
        enrolled = isinstance(paths, production_doc.EnrolledPaths)
        if enrolled:
            lines = document.read_text(encoding="utf-8").splitlines()
            merge = session_staff.production_merge_git(document, lines)
            if paths.integration != source.resolve() or merge.folder != paths.integration or merge.branch != branch:
                raise production_doc.Refusal(f"{document}: source is not the production integration branch")
    except (OSError, ValueError, production_doc.Refusal) as error:
        raise checkpoint_gate.Stop("promote", "held", str(error), "repair the production identity and retry") from error
    if enrolled and owner.name == CARGO_LINER_PRODUCTION:
        if isinstance(approval, LifecycleNoCi):
            raise checkpoint_gate.Stop("promote", "held", "this production requires CI on the integration tip",
                                       "collect CI and retry promotion")
        checkpoint_gate.require_promotion_ci(owner, tip, "cargo-liner")
        integration = f"refs/heads/{branch}"
        local = git(source, "rev-parse", "--verify", integration)
        remote = git(source, "ls-remote", "origin", integration)
        if local != tip or remote != f"{tip}\t{integration}":
            raise checkpoint_gate.Stop("promote", "held", f"collect cargo-liner CI on the integration tip before promoting {tip}",
                                       "collect CI and retry promotion")
    elif isinstance(approval, CollectedCi):
        if ci_workflow_paths(source, tip):
            checkpoint_gate.require_promotion_ci(owner, tip, "standard")
    elif isinstance(approval, LifecycleCi):
        if not re.fullmatch(r"[0-9a-f]{7,64}", approval.verdict):
            raise checkpoint_gate.Stop("promote", "held", "CI verdict must identify a commit by SHA",
                                       "collect CI and retry promotion")
        verdict = git(source, "rev-parse", "--verify", "--end-of-options", f"{approval.verdict}^{{commit}}")
        if verdict != tip:
            raise checkpoint_gate.Stop("promote", "held", f"CI verdict {verdict} differs from promotion commit {tip}",
                                       "collect CI and retry promotion")


def is_main_branch(branch: str) -> bool:
    return branch.removeprefix("refs/heads/") == "main"


class CheckpointMainNotice(NamedTuple):
    unit: str
    phase: str
    merge: str

    def on_main(self, main: str) -> None:
        print(f"send {self.unit}: phase {self.phase} on main {main}; continue with the next step", flush=True)


def _checkpoint_notices(source: Path) -> Path:
    return main_push_lock.common_directory(source) / "checkpoint-main-notices"


def _on_main(source: Path, merge: str, main: str) -> bool:
    result = land_main.run_git(source, "--no-replace-objects", "merge-base", "--is-ancestor", merge, main)
    if result.returncode == 1:
        return False
    _ = land_main.git_output(result, "merge-base")
    return True


def report_checkpoint_publication(source: Path, branch: str, notice: CheckpointMainNotice) -> None:
    """Report the checkpoint and save its later notice if main lacks the merge."""
    if is_main_branch(branch):
        print(f"send {notice.unit}: phase {notice.phase} merged and pushed as {notice.merge}; continue with the next step")
        return
    with main_push_lock.main_push_lock(source):
        saved = json.dumps(notice)
        path = _checkpoint_notices(source) / (sha256(saved.encode()).hexdigest() + ".json")
        try:
            main = land_main.remote_branch_commit(source, "origin", "main")
            if _on_main(source, notice.merge, main):
                notice.on_main(main)
                path.unlink(missing_ok=True)
                return
            status = "not on main"
        except land_main.LandError as error:
            checkpoint_gate.report("main notice", "warning", str(error))
            status = "main status unknown"
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(path, saved + "\n")
        print(f"send {notice.unit}: phase {notice.phase} published to {branch} as {notice.merge}, {status}; "
              + "wait for the on-main notice before the next step", flush=True)


def _report_promoted_checkpoints(source: Path) -> None:
    """Send a notice for each saved checkpoint that origin main now contains."""
    try:
        paths = sorted(_checkpoint_notices(source).glob("*.json"))
        if not paths:
            return
        main = land_main.remote_branch_commit(source, "origin", "main")
    except (OSError, land_main.LandError) as error:
        checkpoint_gate.report("main notice", "warning", str(error))
        return
    for path in paths:
        try:
            row = cast(object, json.loads(path.read_text(encoding="utf-8")))
            match row:
                case [str(unit), str(phase), str(merge)]:
                    if _on_main(source, merge, main):
                        CheckpointMainNotice(unit, phase, merge).on_main(main)
                        path.unlink()
                case _:
                    raise ValueError(f"{path}: invalid checkpoint notice")
        except (OSError, ValueError, land_main.LandError) as error:
            checkpoint_gate.report("main notice", "warning", str(error))


def integration_push_script(production: production_doc.ProductionDocument) -> str:
    if is_main_branch(production.merge_branch) and isinstance(production.enrolled_main, production_doc.LegacyProduction):
        return ""
    return str(Path(integration_push.__file__).resolve())


def require_exact_commit(source: Path, tip: str) -> None:
    try:
        integration_push.require_exact_commit(source, tip)
    except integration_push.PushStop as error:
        raise stop("promote", error) from error


def _push_exact(source: Path, tip: str, destination: str, run_push: PushCommand) -> None:
    def publish(checkout: Path, _command: str, _remote: str, refspec: str) -> str:
        return land_main.push_to_origin(checkout, refspec, run_push)

    try:
        integration_push.push_exact(source, tip, destination, publish)
    except integration_push.PushStop as error:
        raise stop("promote", error) from error


def push_integration(source: Path, tip: str, branch: str, *, run_push: PushCommand = git) -> None:
    """Push the exact commit to a named integration branch."""
    try:
        destination = integration_push.integration_destination(branch)
    except integration_push.PushStop as error:
        raise stop("push", error) from error
    try:
        _push_exact(source, tip, destination, run_push)
    except checkpoint_gate.OriginUnreachable:
        raise
    except checkpoint_gate.Stop as error:
        raise checkpoint_gate.Stop("push", error.state, error.detail, "repair the integration push and retry") from error


def push_checkpoint(production: production_doc.ProductionDocument, tip: str, *, run_push: PushCommand) -> None:
    """Push the exact commit to the branch that accepts checkpoints."""
    source, branch = production.checkout, production.merge_branch
    if is_main_branch(branch) and isinstance(production.enrolled_main, production_doc.LegacyProduction):
        with main_push_lock.main_push_lock(source):
            add_before_direct_main(production, tip)
            _push_exact(source, tip, "refs/heads/main", run_push)
    else:
        push_integration(source, tip, branch, run_push=run_push)


def add_before_direct_main(production: production_doc.ProductionDocument, tip: str) -> None:
    """List 2607 (Opus read point 2): a legacy production that pushes main itself adds its changes first.

    Call it inside the main push lock, before the push. Other productions push no main here.
    """
    if not integration_push_script(production):
        add_changes(production.checkout, production.doc, "main", tip)


def publish_waiting_rows(source: Path) -> None:
    """Add the waiting Save rows to main inside this promotion's main push lock hold.

    A failure is one report line and never fails the promotion; the notes timer tries again.
    """
    published = live_settings.publish_in_merge(source)
    if published.lines:
        checkpoint_gate.report("settings", "warning" if published.failed else "ok", "; ".join(published.lines))


def add_changes(source: Path, document: Path, branch: str, tip: str,
                record: staff.StaffSnapshot | None = None) -> None:
    """List 2607: add each change to its item before main moves; a change not added stops the push.

    The add runs inside the main push lock, so each of its file lock waits has the review publication time
    limit (merge_checkpoint.conf review_publication_timeout_seconds; Opus read point 7). A lock that another
    writer holds then stops this push before a write, and main stays free for the next one. The limit is
    a context value, so it holds in any thread: the merge checkpoint, gate.py and fast_track call this from the
    thread of their command.
    """
    from scripts.lib import conf, file_lock
    from scripts.production import change_review

    limit = conf.read_or_repository("merge_checkpoint", missing_keys_from_repository=True).whole(
        "review_publication_timeout_seconds")
    try:
        with file_lock.wait_limit(limit):
            added = change_review.add_changes(source, document, branch, tip, record)
    except file_lock.LockWaitExpired as error:
        raise checkpoint_gate.Stop("promote", "failed", f"a List lock stayed held past {limit} seconds: {error}",
                                   "rerun this checkpoint when the List is free; main did not move") from error
    except (change_review.ChangeReviewError, OSError, UnicodeError) as error:
        raise checkpoint_gate.Stop("promote", "failed", str(error),
                                   "repair the change list, then rerun this checkpoint; main did not move") from error
    if added:
        checkpoint_gate.report("changes", "ok", f"{len(added)} change(s) added to their items before main moved")


def publish(approval: PromotionApproval, source: Path, branch: str, tip: str,
                    destinations: Callable[[ApprovedPromotion], None], *,
                    record: staff.StaffSnapshot | None = None) -> PublishedMain:
    """Return the approved SHA after the destinations publish it."""
    with main_push_lock.main_push_lock(source):
        require_exact_commit(source, tip)
        require_approval(source, branch, tip, approval)
        if not isinstance(approval, FastTrackInstall):
            add_changes(source, approval.document, branch, tip, record)
        try:
            destinations(ApprovedPromotion(tip))
        finally:
            _report_promoted_checkpoints(source)
        publish_waiting_rows(source)
        return PublishedMain(tip)


def publish_legacy_main(source: Path, tip: str,
                                destinations: Callable[[ApprovedPromotion], None], document: Path, *,
                                record: staff.StaffSnapshot | None = None) -> PublishedMain:
    """Complete publication for the legacy direct-main production."""
    with main_push_lock.main_push_lock(source):
        require_exact_commit(source, tip)
        add_changes(source, document, "main", tip, record)
        destinations(ApprovedPromotion(tip))
        publish_waiting_rows(source)
        return PublishedMain(tip)


# push_direct.sh starts integration_push.py; this start runs the same command line.
if __name__ == "__main__":
    raise SystemExit(integration_push.main())
