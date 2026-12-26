"""Render one navigation shell for the administrative pages."""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from enum import Enum, StrEnum, auto
from hashlib import sha256
import hashlib
import html
import importlib
import json
from pathlib import Path
import re
import subprocess
import sys
from threading import Lock
from time import monotonic
from typing import Literal, NotRequired, TypedDict, cast
from urllib.parse import unquote, urlsplit, urlunsplit

from scripts.accounts import accounts, moves, next_moves, pane_moves, refusals, role_map
from scripts.accounts.pane_moves import ChangeStart
from scripts.herdr import herdr_types
from scripts.lib import atomic_file, conf, file_lock, models_registry, registry_rows, session_footer
from scripts.lib.user_zone import user_zone
from scripts.production import list_records, record_store, staff, the_list, workflow
from scripts.production.development_roles import is_test_kind
from scripts.production.change_review import ChangeReviewError
from scripts.production.production_doc import Refusal
from scripts.review_links import (
    accounts_page, change_page, console_down, console_theme, for_you, new_item_dialog, page_frame, quota_badge, review_link,
    review_legacy, review_submissions, save_outbox, waiting_presses,
)
from scripts.review_links.settings_page import PAGE_PATH as SETTINGS_PATH
from scripts.for_you.action import FOR_YOU_QUERY
from scripts.whoami.note_file import NumberedAccountLabel, parse_account_label

PHONE_QUERY = "(max-width:680px)"

PAGE_NAME = "console.html"
# The console posts the open page here and reads which other pages hold new items.
NEWS_NAME = "news"
MENU_VERSION = "__MENU_VERSION__"
ACTION_FIELDS = ("item", "jump", "row", "key", "filter-key", "body")
REVIEW_PLACE_SCRIPT = (review_legacy.SCRIPT
    + f"const actionCardKey=new RegExp({json.dumps('^(?:' + for_you.CARD_KEY.pattern + ')$')});"
    + f"const actionFields={json.dumps(ACTION_FIELDS)},needsMeQuery={json.dumps(FOR_YOU_QUERY)};"
    + r"""function actionPlace(params){
 return actionFields.some(name=>params.getAll(name).some(key=>actionCardKey.test(key)));
}
reviewPlaceOptions.actionPlace=actionPlace;
function legacyReviewPlace(params, legacy=''){
 if(actionPlace(params)){
  for(const name of new Set(params.keys())) params.delete(name);
  if(parent!==window){
   history.replaceState(null,'',location.pathname);
   window.frameElement?.openNeedsMe?.();
  }else location.replace('/console/'+needsMeQuery);
  return;
 }
 if(params.get('type')==='for-you'){
  params.delete('type');
  if(!params.has('item')) params.delete('item-kind');
  history.replaceState(null,'',location.pathname+'#'+params);
  if(parent!==window) parent.postMessage('console-place',location.origin);
 }
 if((params.get('legacy') || legacy)==='investigation' && params.get('type')==='investigation')
  params.set('type','investigations');
 reviewPlace(params,legacy);
}
""")
ICON_NAMES = frozenset(("list-checks", "inbox", "hammer", "cloud", "server", "hard-drive", "image", "message-circle-question", "panel-left-close",
                        "panel-left-open", "menu", "refresh-cw", "sparkle", "users", "search", "torus", "clapperboard", "bell", "plug", "workflow"))
SETTINGS_ICON = ('<svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
                 'stroke-width="1.8" stroke-linejoin="round"><path d="m9 3-.7 2.7-2 .9L3.8 6 2 9l1.9 1.9v2.2L2 15l1.8 3 '
                 '2.5-.6 2 .9L9 21h6l.7-2.7 2-.9 2.5.6 1.8-3-1.9-1.9v-2.2L22 9l-1.8-3-2.5.6-2-.9L15 3Z"/>'
                 '<circle cx="12" cy="12" r="3.2"/></svg>')
REFERENCE = re.compile(r"python:([a-zA-Z_][\w.]*)\:([a-zA-Z_]\w*)")
# The console folder keeps the items each page held when the user last opened it, for every browser.
SEEN_NAME = ".review-link-seen.json"
SEEN_LOCK = ".review-link-seen.lock"
ITEM_ERRORS = (*review_link.SNAPSHOT_ERRORS, ChangeReviewError, Refusal)


class AccountsMoveAction(StrEnum):
    PREVIEW = "preview"
    SUBMIT = "submit"


@dataclass(frozen=True)
class AccountsMoveRequest:
    scope: moves.ProfileMoveScope
    target: moves.ProfileMoveTarget
    request_id: str
    profile_key: str
    family: str


@dataclass(frozen=True)
class AccountsMoveSubmission(AccountsMoveRequest):
    preview_id: str

    @property
    def saved_request(self) -> str:
        # The controller keeps continuing moves. The next-job route has its own receipt.
        return sha256(f"accounts next job {self.request_id}".encode()).hexdigest() if self.profile_key else self.request_id

    @property
    def inputs(self) -> str:
        return moves.profile_submission_inputs(self.scope, self.target)


ACCOUNT_MOVE_GROUPS = {group: "worker" if group == "workers" else role
                       for role, group, _, _ in moves.PROFILE_ROLES if group}
DOCUMENT_PROFILE_ROLES = frozenset(role for role, group, _, _ in moves.PROFILE_ROLES if not group)
PROFILE_MOVE_ROLES = frozenset(role for role, _, _, _ in moves.PROFILE_ROLES)


def _move_object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("Send an Accounts move as an object.")
    return cast(dict[str, object], value)


def _move_text(value: object) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or not value.isprintable():
        raise ValueError("Supply all fields for the Accounts move.")
    return value


def _move_id(value: object) -> str:
    identifier = _move_text(value)
    if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", identifier):
        raise ValueError("Use 1 to 64 letters, digits or hyphens for move IDs.")
    return identifier


def _test_named_profile(record: staff.StaffSnapshot, name: str) -> bool:
    member = record.resolve_member_reference(name)
    return isinstance(member, staff.StaffRow) and is_test_kind(member.kind)


def accounts_move_request(value: object) -> AccountsMoveRequest:
    fields = _move_object(value)
    action = AccountsMoveAction(_move_text(fields.get("action")))
    expected = {"action", "scope", "target", "request_id"}
    if action is AccountsMoveAction.SUBMIT:
        expected.add("preview_id")
    if fields.keys() != expected:
        raise ValueError("Send one Accounts move with its required fields.")
    scope = _move_object(fields["scope"])
    profile_key = ""
    if scope.keys() == {"profile_key"}:
        profile_key = _move_text(scope["profile_key"])
        role, separator, component = profile_key.partition(".")
        if role not in DOCUMENT_PROFILE_ROLES or not separator:
            raise ValueError("Select an exact named designer or reviewer profile.")
        member = _move_text(registry_rows.decode_component(component))
    elif scope.keys() == {"group", "member"}:
        role = ACCOUNT_MOVE_GROUPS.get(_move_text(scope["group"]), "")
        member = _move_text(scope["member"])
        if not role:
            raise ValueError("Select the member's Accounts group.")
    elif scope.keys() == {"role"}:
        role, member = _move_text(scope["role"]), ""
        if role not in PROFILE_MOVE_ROLES:
            raise ValueError("Select an Accounts profile role.")
    else:
        raise ValueError("Select a role, member ID or exact named profile.")
    target = _move_object(fields["target"])
    family = ""
    if "remove_override" in target:
        if target != {"remove_override": True} or target["remove_override"] is not True:
            raise ValueError("Remove override accepts no account or profile.")
        desired = moves.ProfileMoveTarget(remove_override=True)
    else:
        if not target or target.keys() - {"account", "profile"} or (profile_key and "account" in target):
            raise ValueError("Select a valid account or profile for the move.")
        account = _move_text(target["account"]) if "account" in target else ""
        if "profile" in target:
            profile = models_registry.parse_role_profile(_move_text(target["profile"]))
            family = profile.family
            effort = profile.effort.name if isinstance(profile.effort, models_registry.ConfiguredEffort) else ""
            desired = moves.ProfileMoveTarget(profile.model, effort, account)
        else:
            desired = moves.ProfileMoveTarget(account=account)
    if not member and not desired.model and role in DOCUMENT_PROFILE_ROLES:
        raise ValueError("Select a model for the role.")
    request_id = _move_id(fields["request_id"])
    selection = moves.ProfileMoveScope(role, member)
    if action is AccountsMoveAction.SUBMIT:
        return AccountsMoveSubmission(selection, desired, request_id, profile_key, family,
                                      _move_id(fields["preview_id"]))
    return AccountsMoveRequest(selection, desired, request_id, profile_key, family)


def _move_profile(profile: moves.PreviewProfile) -> str:
    return f"{profile['family']}:{profile['model']}:{profile['effort']}" if profile["model"] else ""


def _same_profile(left: moves.PreviewProfile, right: moves.PreviewProfile) -> bool:
    if left["family"] != "claude" or right["family"] != "claude":
        return left == right
    return (left["effort"] == right["effort"]
            and session_footer.claude_model_key(left["model"]) == session_footer.claude_model_key(right["model"]))


def accounts_move_reply(report: moves.ModelPreview, *, profile_key: str = "", admitted: bool = False,
                        request_id: str = "", target: moves.ProfileMoveTarget | None = None,
                        preview: moves.ModelPreview | None = None,
                        scope: moves.ProfileMoveScope | None = None,
                        change_start: ChangeStart = ChangeStart.NOT_KNOWN) -> dict[str, object]:
    """Give the form the requested values and the native evidence separately."""
    result_rows: list[dict[str, object]] = []
    preview_id = moves.profile_preview_digest(report["preview_id"])
    entries = report.get("members")
    if scope is not None and not scope.member and not entries:
        name = next((title for role, _, _, title in moves.PROFILE_ROLES if role == scope.role), scope.role)
        entries = [moves.ProfileMemberResult(member=name, owner=f"role:{scope.role}", account=report["account"],
            actual_profile=report["actual_profile"], profile=report["profile"], eligible=report["eligible"],
            reason=report["reason"], revision=report["revision"], operation_id="", status=report.get("status", "preview"))]
    if entries is None:
        entries = [moves.ProfileMemberResult(member=profile_key or report.get("member", ""),
            owner=report.get("owner", "") or profile_key, account=report["account"],
            actual_profile=report["actual_profile"], profile=report["profile"], eligible=report["eligible"],
            reason=report["reason"], revision=report["revision"], operation_id="", status=report.get("status", "preview"))]
    for item in entries:
        desired, actual = _move_profile(item["profile"]), _move_profile(item["actual_profile"])
        account = item["account"]
        before_account = item.get("actual_account", "")
        revision = item["revision"]
        bound = (next((member for member in preview.get("members", ()) if member["owner"] == item["owner"]), None)
                 if preview is not None else item)
        expected_revision = bound["revision"] if bound is not None else revision
        row: dict[str, object] = dict(member_id=item["owner"], name=item["member"], actual_profile=actual,
            desired_profile=desired, actual_account=before_account, desired_account=account,
            eligible=item["eligible"], reason=item["reason"], source=report["source"], revision=expected_revision)
        if profile_key:
            row.update(profile_key=profile_key, next_job=True)
        if not admitted:
            row["change_start"] = change_start
        else:
            status = item["status"]
            observed = item.get("observed_profile")
            observed_account = item.get("observed_account", "")
            if status == "confirmed" and item["actual_profile"]["family"] != item["profile"]["family"]:
                # The controller checks the destination home before it confirms a family switch.
                observed_account = observed_account or account
            proved = (bound is not None and expected_revision == revision
                      and _same_profile(bound["profile"], item["profile"]) and bound["account"] == account
                      and status == "confirmed" and observed is not None and _same_profile(observed, item["profile"])
                      and bool(account) and observed_account == account and bool(revision))
            state = ("proved" if proved else "saved" if (profile_key and status == "confirmed") or status == "scheduled"
                     else "failed" if status == "rolled back" else "pending")
            row.update(state=state, operation_id=item["operation_id"] or report.get("operation_id", ""),
                       request_id=request_id or report["request_id"], preview_id=preview_id)
            if state == "pending" and status == "confirmed" and not item["reason"]:
                row["reason"] = "The page cannot confirm the selected model and account."
            if proved:
                row["proof"] = dict(profile=desired, account=observed_account, revision=revision)
            if target is not None:
                group = next((group for group, role in ACCOUNT_MOVE_GROUPS.items()
                              if role == report["role"].removesuffix("s")), "")
                row["scope"] = ({"profile_key": profile_key} if profile_key else
                                {"role": scope.role} if scope is not None and not scope.member else
                                {"group": group, "member": item["owner"]})
                row["target"] = ({"remove_override": True} if target.remove_override else
                                 {key: value for key, value in (("account", target.account),
                                  ("profile", f"{item['profile']['family']}:{target.model}:{target.effort}"
                                   if target.model else "")) if value})
        short = accounts.move_reason_sentence(item.get("short_reason") or str(row["reason"]))
        if short != row["reason"] or (not admitted and not item["eligible"]):
            row["short_reason"] = short
        result_rows.append(row)
    pending = admitted and (report.get("status") == "pending" or any(row.get("state") == "pending" for row in result_rows))
    return dict(state="pending" if pending else "saved" if admitted else "preview", members=result_rows,
                preview_id=preview_id, request_id=request_id or report["request_id"],
                operation_id=report.get("operation_id", ""), source=report["source"],
                revision=report["revision"], reason=report["reason"], short_reason=accounts.move_reason_sentence(report["reason"]),
                actual_account=report.get("actual_account", ""))


def _read_move_report(text: str) -> moves.ModelPreview:
    parsed = cast(object, json.loads(text))
    if not isinstance(parsed, dict):
        raise ValueError("The saved Accounts move report is invalid.")
    return cast(moves.ModelPreview, cast(object, parsed))


def _move_report(saved: moves.ProfileSubmission) -> moves.ModelPreview:
    report = _read_move_report(saved.result or saved.preview)
    report["operation_id"] = saved.operation_id
    if not saved.result:
        report["status"] = "pending"
    return report


def saved_accounts_move(request: AccountsMoveSubmission) -> moves.ProfileSubmission | None:
    return moves.read_profile_submission(request.saved_request, request.inputs, request.preview_id, digest=True)


def _verify_move_family(request: AccountsMoveRequest, report: moves.ModelPreview) -> None:
    if request.family and report["profile"]["family"] != request.family:
        raise ValueError("The selected model belongs to a different family.")


def _already_saved_next_job(request: AccountsMoveRequest, report: moves.ModelPreview) -> bool:
    snapshot = models_registry.preview_snapshot()
    key = report["key"]
    if request.target.remove_override:
        if any(row.section == "roles" and row.key == key for row in snapshot.rows):
            return False
    else:
        desired = models_registry.role_profile(cast(Literal["claude", "codex"], request.family),
                                              request.target.model, report["profile"]["effort"]).value()
        if not any(row.section == "roles" and row.key == key and row.value == desired for row in snapshot.rows):
            return False
    owner = models_registry.resolve_profile_owner(request.scope.role, request.scope.member, staff.StaffSnapshot(()))
    settings = models_registry.resolve_owned_profile(owner, snapshot).settings
    return (settings.kind, settings.model, settings.effort) == (
        report["profile"]["family"], report["profile"]["model"], report["profile"]["effort"])


def _save_next_job(request: AccountsMoveSubmission, report: moves.ModelPreview, *, retry: bool) -> moves.ModelPreview:
    """Keep a next-job receipt across browser retries."""
    with moves.claim_profile_submission(request.saved_request, request.inputs, request.preview_id,
                                        json.dumps(report, sort_keys=True), digest=True) as saved:
        if saved.result:
            return _move_report(saved)
        if retry and _already_saved_next_job(request, report):
            confirmed = True
        else:
            result = accounts.apply_move(report["preview_id"], request.request_id, scope=request.scope, target=request.target)
            report = result.report.copy()
            confirmed = result.exit_code == 0
        report.update(operation_id=saved.operation_id, status="confirmed" if confirmed else "pending")
        if confirmed:
            report["revision"] = models_registry.current_launch_snapshot().revision
            moves.finish_profile_submission(saved, json.dumps(report, sort_keys=True))
        return report


def _change_start(request: AccountsMoveRequest, report: moves.ModelPreview) -> ChangeStart:
    """Read when the change of one member starts. An open move or a worker that cannot be read gives no promise."""
    record = staff.initial_snapshot()
    row = record.by_id(staff.StaffId(request.scope.member))
    members = report.get("members", [])
    if row is None or len(members) != 1:
        return ChangeStart.NOT_KNOWN
    [member] = members
    try:
        return pane_moves.change_start(row, record, member, request.target.account)
    except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure, subprocess.SubprocessError):
        return ChangeStart.NOT_KNOWN


def accounts_move(request: AccountsMoveRequest) -> dict[str, object]:
    """Validate one Accounts action and use the shared move controller."""
    if not request.scope.member and not request.target.model and not moves.is_profile_pilot_registry(
            models_registry.preview_snapshot().path):
        raise ValueError("Use the configured pilot registry to move test members of a role.")
    saved = saved_accounts_move(request) if isinstance(request, AccountsMoveSubmission) else None
    change_start = ChangeStart.NOT_KNOWN
    if saved is not None and saved.result:
        report = _move_report(saved)
        _verify_move_family(request, report)
    else:
        if request.scope.member:
            record = staff.initial_snapshot()
            if request.profile_key:
                if not _test_named_profile(record, request.scope.member):
                    raise ValueError("The named profile must belong to a test role.")
            else:
                row = record.by_id(staff.StaffId(request.scope.member))
                if row is None or not moves.is_profile_member(row, request.scope.role):
                    raise ValueError("Select a current member by its ID.")
        if isinstance(request, AccountsMoveSubmission) and not request.profile_key:
            result = accounts.apply_move(request.preview_id, request.request_id, scope=request.scope, target=request.target,
                                         digest=True, family=request.family, pilot=True)
            report = result.report
        else:
            report = _move_report(saved) if saved is not None else accounts.preview_move(
                request.scope, request.target, request.request_id, pilot=not request.profile_key)
            _verify_move_family(request, report)
            if isinstance(request, AccountsMoveSubmission):
                if moves.profile_preview_digest(report["preview_id"]) != request.preview_id:
                    raise ValueError("The preview is stale or belongs to a different request.")
                if not report["eligible"]:
                    raise ValueError(report["reason"])
                report = _save_next_job(request, report, retry=saved is not None)
            elif request.scope.member and not request.profile_key:
                change_start = _change_start(request, report)
    saved = saved_accounts_move(request) if isinstance(request, AccountsMoveSubmission) else None
    return accounts_move_reply(report, profile_key=request.profile_key, admitted=isinstance(request, AccountsMoveSubmission),
                               request_id=request.request_id, target=request.target,
                               preview=_read_move_report(saved.preview) if saved is not None else None, scope=request.scope,
                               change_start=change_start)


def pending_accounts_move(request: AccountsMoveRequest, reason: str) -> dict[str, object] | None:
    """Return a retry record only when the controller admitted this request."""
    if not isinstance(request, AccountsMoveSubmission):
        return None
    try:
        saved = saved_accounts_move(request)
    except ValueError:
        return None
    if saved is None or saved.result:
        return None
    report = _move_report(saved)
    report["reason"] = reason
    return accounts_move_reply(report, profile_key=request.profile_key, admitted=True,
                               request_id=request.request_id, target=request.target, scope=request.scope)


def _worker_save_state(saved: moves.ProfileSubmission, member: moves.ProfileMemberResult, target: moves.ProfileMoveTarget,
                       row: staff.StaffRow | None, snapshot: models_registry.ReadOnlyProfileSnapshot) -> bool:
    """Compare stored settings without changing the receipt."""
    if row is not None and isinstance(row.role, staff.KnownWorkerRole):
        claim = moves.read_member_move_claims(row.id).admitted
        if (isinstance(claim, moves.MemberMoveClaim) and claim.request.operation == saved.operation_id
                and not moves.member_move_claim_expired(row.id)):
            member["reason"] = saved.reason or member["reason"]
            return False
        desired = member["profile"]
        switch = member["actual_profile"]["family"] != desired["family"]
        edit = bool(target.model) or target.remove_override
        check_account = switch or not edit or bool(target.account) and target.account != member.get("actual_account")
        family = "codex" if desired["family"] == "codex" else "claude"
        matches = True
        if edit:
            try:
                profile = models_registry.resolve_profile("worker", row.name, "", row.id, row.role.value, snapshot,
                                                          kind=row.kind, requested_family=family)
                matches = (models_registry.is_named_profile_key(profile.key, "worker") != target.remove_override
                           and profile.settings[:3] == (family, desired["model"], desired["effort"]))
            except models_registry.MissingRoleModel:
                matches = False
        if check_account or isinstance(row.paused, staff.Paused) or isinstance(row.resume_pending, staff.ResumePending):
            pin = moves.stored_worker_pin(row, "workers" if family == "codex" else "showrunners")
            if matches and check_account:
                account = pin.label if isinstance(pin, NumberedAccountLabel) else ""
                if not account and (family == "codex" and not switch or target.remove_override and not target.account):
                    account = accounts.profile_preview_account(role_map.read_authoritative_role_map(), family, "showrunners",
                                                               claude_worker=True, test_role=is_test_kind(row.kind)).label
                matches = bool(account) and account == member["account"]
        if matches:
            member.update(status="scheduled", reason="")
            return True
    member.update(status="rolled back", reason=saved.reason or "The save did not finish. Select Move and save again.")
    return True


@dataclass
class WorkerSaveRead:
    record: staff.StaffSnapshot | None = None
    snapshot: models_registry.ReadOnlyProfileSnapshot | None = None
    queued: set[str] | None = None
    queue_read: bool = False

    def resolve(self, saved: moves.ProfileSubmission, report: moves.ModelPreview, target: moves.ProfileMoveTarget) -> bool:
        """Use one queue read for the page or Clear. Keep requests pending if a read fails."""
        try:
            if moves.profile_submission_is_running(saved):
                return False
            if self.snapshot is None:
                self.snapshot = models_registry.preview_snapshot()
            if saved.registry and Path(saved.registry).resolve() != self.snapshot.path.resolve():
                return False
            if not self.queue_read:
                self.queue_read = True
                self.queued = {entry.controller_request for entry in next_moves.read_profile_next_moves()}
            if self.queued is None or saved.request_id in self.queued:
                return False
            if self.record is None:
                self.record = staff.initial_snapshot()
            [item] = report.get("members", [])
            row = self.record.by_id(staff.StaffId(item["owner"]))
            if _worker_save_state(saved, item, target, row, self.snapshot):
                report["status"] = item["status"]
                return True
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError,
                staff.StaffRefused, subprocess.SubprocessError) as error:
            print(f"Accounts move receipt {saved.request_id}: {error}", file=sys.stderr)
        return False


@dataclass(frozen=True)
class RoleMoveReceipt:
    scope: moves.ProfileMoveScope
    report: moves.ModelPreview
    rows: list[dict[str, object]]
    ended_ns: int | None


def _role_move_receipt(saved: moves.ProfileSubmission, modified: int, zone: tzinfo, workers: WorkerSaveRead) -> RoleMoveReceipt:
    """Use the same completion time for the log and both Clear actions."""
    scope, target = saved.request_target()
    key = (f"{scope.role}.{registry_rows.encode_component(scope.member)}"
           if scope.role in DOCUMENT_PROFILE_ROLES and scope.member else "")
    report = _move_report(saved)
    for item in (report, *report.get("members", ())):
        for profile in (item["actual_profile"], item["profile"]):
            if not all(type(value) is str for value in (profile["family"], profile["model"], profile["effort"])):
                raise ValueError("Invalid move profile.")
        if type(item["account"]) is not str:
            raise ValueError("Invalid move account.")
    resolved = (not saved.result and scope.role in ("worker", "workers") and bool(scope.member)
                and workers.resolve(saved, report, target))
    reply = accounts_move_reply(report, profile_key=key, admitted=True, target=target,
                                preview=_read_move_report(saved.preview), scope=scope)
    rows = cast(list[dict[str, object]], reply["members"])
    ended = None
    if saved.result or resolved:
        ended = saved.ended_ns if saved.ended_ns is not None else modified
        try:
            _ = datetime.fromtimestamp(ended // 10**9, zone)
        except (OverflowError, OSError) as error:
            raise ValueError("Invalid local move time.") from error
    return RoleMoveReceipt(scope, report, rows, ended)


def clear_moves(batch: str) -> accounts_page.Saved | accounts_page.Refused | accounts_page.SaveFailed:
    selection: str | int
    if re.fullmatch(r"role:all:-?[0-9]{1,21}", batch):
        selection = int(batch.removeprefix("role:all:"))
    elif re.fullmatch(r"role:[a-f0-9]{64}", batch):
        selection = batch.removeprefix("role:")
    else:
        return accounts_page.clear_moves(batch)
    try:
        zone = user_zone()
        workers = WorkerSaveRead()
        moves.clear_profile_moves(selection, lambda saved, modified: _role_move_receipt(saved, modified, zone, workers).ended_ns)
    except moves.ActiveMoveNotCleared as error:
        return accounts_page.Refused(str(error))
    except (OSError, ValueError):
        return accounts_page.SaveFailed("The move could not be cleared.")
    return accounts_page.Saved()


def _open_role_failures(progress: str, rows: list[dict[str, object]]) -> list[dict[str, object]]:
    """Read completed failures from role progress. Other moves store different progress data."""
    try:
        members = _read_move_report(progress).get("members", [])
        failures = {item["owner"]: item for item in members if item["status"] == "rolled back"}
        return [dict(row, reason=item["reason"], short_reason=accounts.move_reason_sentence(item.get("short_reason", "")))
                for row in rows if (item := failures.get(str(row["member_id"]))) is not None and type(item["reason"]) is str]
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return []


def _move_receipts(member_names: dict[staff.StaffId, str], zone: tzinfo | None = None,
                   workers: WorkerSaveRead | None = None) -> tuple[list[dict[str, object]], list[accounts_page.RoleMove]]:
    workers = workers or WorkerSaveRead()
    zone = zone or user_zone()
    history: list[accounts_page.RoleMove] = []
    receipts: list[dict[str, object]] = []
    for modified, saved in moves.ordered_profile_submissions():
        try:
            receipt = _role_move_receipt(saved, modified, zone, workers)
            receipts.extend(receipt.rows)
            if saved.cleared_order_ns is not None:
                continue
            role, member = receipt.scope.role, receipt.scope.member
            report, rows, ended = receipt.report, receipt.rows, receipt.ended_ns
            name = next((title for key, _, _, title in moves.PROFILE_ROLES if key == role), role)
            before, after, destination = report["actual_profile"], report["profile"], report["account"]
            if member and rows:
                owner = staff.StaffId(str(rows[0]["member_id"]))
                name = member_names.get(owner, str(rows[0]["name"]) or member)
                if items := report.get("members"):
                    before, after, destination = items[0]["actual_profile"], items[0]["profile"], items[0]["account"]
            failed = [row for row in rows if row["state"] == "failed"]
            pending = [row for row in rows if row["state"] == "pending"]
            if ended is None:
                state = "pending"
                if saved.progress:
                    failed = _open_role_failures(saved.progress, rows) or failed
            elif pending or not rows or report.get("status") == "pending":
                state = "unconfirmed"
            elif failed or report.get("status") == "rolled back" or report.get("exit_code"):
                state = "failed"
            elif any(row["state"] == "saved" for row in rows):
                state = "saved"
            else:
                state = "proved"
            reason = title = ""
            if failed or state in ("failed", "unconfirmed"):
                issues = failed or pending
                title = str(issues[0]["reason"] if issues else "") or report["reason"]
                short = issues[0].get("short_reason") if issues else ""
                reason = str(short or accounts.move_reason_sentence(title))
                if not reason:
                    reason = "The page cannot confirm the selected model and account."
                if failed and len(rows) > 1:
                    names = [member_names.get(staff.StaffId(str(row["member_id"])), str(row["name"])) for row in failed]
                    reason = f'{len(names)} did not move ({", ".join(names)}). {reason}'
                    title = "\n".join(f'{name}: {row["reason"]}' for name, row in zip(names, failed))
            elif state == "saved" and role in DOCUMENT_PROFILE_ROLES and not member:
                reason = report["reason"]
            history.append(accounts_page.RoleMove(saved.log_id, ended, name, before, after,
                                                   destination, state, reason, title))
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as error:
            print(f"Accounts move receipt {saved.request_id}: {error}", file=sys.stderr)
    return receipts, history


def _accounts_profile_choices(snapshot: models_registry.ConfigurationSources) -> list[str]:
    values = {(row.section, row.key): row.value for row in snapshot.rows}
    choices: set[str] = set()
    for (section, name), value in values.items():
        if section in ("claude.agents", "codex.agents", "claude.families", "codex.families"):
            family, _, kind = section.partition(".")
            allowed = values.get((f"{family}.agents", value), "") if kind == "families" else value
            choices.update(f"{family}:{name}:{effort.strip()}" for effort in allowed.split(",") if effort.strip())
    return sorted(choices, key=lambda choice: (choice.rpartition(":")[0], accounts.effort_rank(choice.rpartition(":")[2]), choice))


def _profile_model_labels(snapshot: models_registry.ConfigurationSources) -> dict[str, str]:
    return {f"{row.section.partition('.')[0]}:{row.key}": row.value for row in snapshot.rows
            if row.section in ("claude.families", "codex.families")}


class ProfileAccountChoice(TypedDict):
    label: str
    left: str
    fable: str
    picked: bool


def _profile_capacity(choices: list[str], labels: dict[str, str],
                      snapshot: models_registry.ConfigurationSources) -> dict[str, list[ProfileAccountChoice]]:
    sections = models_registry.parse_registry(snapshot.text)
    known = refusals.registry_families(sections)
    now = datetime.now(timezone.utc)
    by_family: dict[tuple[str, refusals.ModelFamily | refusals.UnknownFamily], list[ProfileAccountChoice]] = {}
    capacity: dict[str, list[ProfileAccountChoice]] = {}
    for value in choices:
        key, _, _ = value.rpartition(":")
        if key in capacity:
            continue
        family, _, model = key.partition(":")
        if family not in ("claude", "codex"):
            continue
        native = labels.get(key, model)
        bucket = (family, refusals.model_family(native, known) if family == "claude" else refusals.UNKNOWN_FAMILY)
        if bucket not in by_family:
            ready = accounts.profile_account_capacity(family, native, known, now)
            by_family[bucket] = [
                ProfileAccountChoice(label=reason.label, picked=reason.label == ready.picked,
                    left=f"{reason.weekly.left:.1f}%" if isinstance(reason.weekly, accounts.ReadingWindow) else "",
                    fable=f"{reason.fable.left:.0f}%" if isinstance(reason.fable, accounts.ReadingWindow) else "")
                for reason in ready.choices]
        capacity[key] = by_family[bucket]
    return capacity


def accounts_move_data() -> dict[str, object]:
    """Read one current Accounts snapshot and the saved move receipts."""
    record = staff.initial_snapshot()
    snapshot = models_registry.preview_snapshot()
    revision = snapshot.revision
    # The labels alone: a status read also scans the live sessions of every role (List 2801).
    numbered = (account for label in accounts.claude_status_labels() | accounts.codex_status_labels()
                if isinstance(account := parse_account_label(label), NumberedAccountLabel))
    account_rows = [dict(label=account.label, family=account.tool)
                    for account in sorted(numbered, key=lambda account: (account.tool, account.number))]
    members: list[dict[str, object]] = []
    role_defaults: list[dict[str, object]] = []
    pilot_registry = moves.is_profile_pilot_registry(snapshot.path)

    def display_name(row: staff.StaffRow) -> str:
        if row.kind == "worker" and (parent := record.parent_of(row)) is not None:
            return f"{parent.name}/{row.name}"
        return row.name

    cache: models_registry.ProfileSettingsCache = {}
    by_role = {role: [row for row in record.rows if moves.is_profile_member(row, role)]
               for role, group, _, _ in moves.PROFILE_ROLES if group}
    member_names = {row.id: display_name(row) for rows in by_role.values() for row in rows}
    counts = Counter(member_names.values())
    for rows in by_role.values():
        for row in rows:
            if counts[member_names[row.id]] > 1:
                member_names[row.id] = record.qualified_name(row)
    needs_capacity = False
    for role, group, member_role, title in moves.PROFILE_ROLES:
        owner = models_registry.resolve_profile_owner(role, "", record)
        try:
            profile = models_registry.resolve_owned_profile(owner, snapshot, cache=cache)
        except ValueError:
            value = ""
        else:
            value = profile.triple.value()
        for row in sorted(by_role.get(role, ()), key=lambda row: member_names[row.id]):
            member_owner = models_registry.resolve_profile_owner(role, row.id, record)
            live = not is_test_kind(row.kind)
            family: models_registry.ProfileFamily = models_registry.member_family(row) if live else "assigned"
            try:
                profile = models_registry.resolve_owned_profile(member_owner, snapshot, requested_family=family, cache=cache)
            except models_registry.MissingRoleModel:
                profile = None
            if not live and isinstance(row.ownership, staff.RecordedOwnership):
                family = row.ownership.family
            elif profile:
                family = profile.settings.kind
            home = row.home
            account = Path(home.path).name.lstrip(".") if isinstance(home, staff.SessionHome) else ""
            override = profile is not None and models_registry.is_named_profile_key(profile.key, "worker" if group == "workers" else role)
            members.append(dict(id=row.id, name=member_names[row.id], group=group, live=live,
                                account=account, profile=profile.triple.value() if profile else "",
                                role=role, role_label=member_role, source=profile.key if profile else "", override=override, revision=revision,
                                family=family))
        editable = bool(value)
        needs_capacity |= bool(group) and editable
        role_defaults.append(dict(role=role, group=group, name=title, profile=value, editable=editable,
                                  live=not pilot_registry))
    needs_capacity |= bool(members)
    model_keys = {key for row in snapshot.rows if row.section == "roles" and row.key
                  if (key := registry_rows.parse_role_key(row.key)).setting == "model"}
    zone = user_zone()
    receipts, history = _move_receipts(member_names, zone, WorkerSaveRead(record, snapshot))
    model_keys.update(registry_rows.parse_role_key(f"{key}.model") for receipt in receipts
                      if receipt["state"] == "pending" and receipt.get("target") == {"remove_override": True}
                      and isinstance(key := receipt.get("profile_key"), str))
    for role in sorted(DOCUMENT_PROFILE_ROLES):
        names = ("", *sorted(key.components[0] for key in model_keys if key.role == role and key.components))
        for name in names:
            owner = models_registry.resolve_profile_owner(role, name, record)
            profile = models_registry.resolve_owned_profile(owner, snapshot, cache=cache)
            key = owner.key.removesuffix(".model")
            members.append(dict(id=key, name=key, group=role, live=False, profile_key=key, account="", profile=profile.triple.value(),
                                source=profile.key, override=profile.key == owner.key, revision=revision,
                                editable=_test_named_profile(record, name)))
    profiles = _accounts_profile_choices(snapshot)
    labels = _profile_model_labels(snapshot)
    capacity_error = ""
    try:
        capacity = _profile_capacity(profiles, labels, snapshot) if needs_capacity else {}
    except (accounts.AccountsError, conf.Unusable, OSError):
        capacity = {}
        capacity_error = "The account capacity could not be read."
    return dict(members=members, accounts=account_rows, profiles=profiles, receipts=receipts,
                role_history=accounts_page.role_move_history(history, zone, labels),
                roles=role_defaults, model_labels=labels, capacity=capacity, capacity_error=capacity_error)


def accounts_move_notes() -> tuple[str, ...]:
    """Read the saved test pin cleanup reason and retry command."""
    notes: list[str] = []
    for path in sorted((moves.store_file().parent / "test-pin-expiry").glob("*.log")):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            continue
        notes.extend(line for line in lines[-1:] if line.startswith("Test pin cleanup pending: "))
    return tuple(notes)


class NewsRequest:
    """Supply the review root and share reads during one collection of item sets."""

    def __init__(self, root: Path) -> None:
        self.root: Path = root
        self.results: dict[Callable[[Path], object], object] = {}

    def shared[T](self, function: Callable[[Path], T]) -> T:
        """Run a function of the root once per collection."""
        if function not in self.results:
            self.results[function] = function(self.root)
        return cast(T, self.results[function])


class PageNotRead(Enum):
    """The page exists, but its items have no result yet."""
    NO_RESULT = auto()


# A page's items function names the items that wait on the page, such as its waiting changes.
ItemsFunction = Callable[[NewsRequest], frozenset[str] | PageNotRead]


@dataclass(frozen=True)
class AvailablePage:
    """A page has a same-origin path under the review root."""

    path: str


@dataclass(frozen=True)
class UnavailablePage:
    """The page's URL function could not supply a path."""


@dataclass(frozen=True)
class ConsolePage:
    identity: str
    label: str
    icon: str
    title: str
    destination: AvailablePage | UnavailablePage
    items: ItemsFunction | None = None


def read_pages(*, fixture_paths: Mapping[str, str] | None = None) -> tuple[ConsolePage, ...]:
    """Resolve all configured pages and sort them by label."""
    values = conf.read("console").values()
    identities = dict.fromkeys(key.split(".")[1] for key in values
                               if re.fullmatch(r"page\.[a-z][a-z0-9_-]*\.(label|icon|title|url|items)", key))
    pages: list[ConsolePage] = []
    for identity in identities:
        prefix = f"page.{identity}."
        label, icon, title, reference, items = (values.get(prefix + key, "") for key in ("label", "icon", "title", "url", "items"))
        if not label or not title or icon not in ICON_NAMES:
            raise ValueError(f"{prefix}: provide a label, title, and supported Lucide icon")
        if fixture_paths is None:
            destination = resolve(prefix + "url", reference)
        else:
            path = fixture_paths.get(identity)
            destination = AvailablePage(path) if path else UnavailablePage()
        pages.append(ConsolePage(identity, label, icon, title, destination,
                                 resolve_items(prefix + "items", items) if items else None))
    if not pages:
        raise ValueError("console.conf has no page entries")
    return tuple(sorted(pages, key=lambda page: page.label.casefold()))


def read_rebuilds() -> AvailablePage | UnavailablePage:
    """Resolve the page that lists open rebuild needs for the rebuild link."""
    return resolve("rebuilds.url", conf.read("console").values().get("rebuilds.url", ""))


def resolve(key: str, reference: str) -> AvailablePage | UnavailablePage:
    """Call a configured URL function and keep its path under the review root."""
    match = REFERENCE.fullmatch(reference)
    if match is None:
        raise ValueError(f"{key}: expected python:<module>:<function>")
    module = importlib.import_module(match[1])
    try:
        resolver = cast(object, getattr(module, match[2]))
    except AttributeError:
        return UnavailablePage()
    if not callable(resolver):
        raise ValueError(f"{key}: the configured function is not callable")
    try:
        path = cast(Callable[[], str], resolver)()
        parsed = urlsplit(path)
        if parsed.scheme or parsed.netloc:
            origin = f"{review_link.link_host()}:{conf.read('review_links').whole('server_port')}"
            if parsed.scheme != "http" or parsed.netloc != origin:
                raise ValueError("the page URL must use the configured review origin")
            path = urlunsplit(("", "", parsed.path, parsed.query, parsed.fragment))
        if (not path.startswith("/") or path.startswith("//")
                or "\\" in unquote(path) or ".." in unquote(parsed.path).split("/")):
            raise ValueError("the page path must stay under the review root")
        return AvailablePage(path)
    except review_link.SNAPSHOT_ERRORS:
        return UnavailablePage()


def resolve_items(key: str, reference: str) -> ItemsFunction:
    """Load the function that names a page's waiting items."""
    match = REFERENCE.fullmatch(reference)
    if match is None:
        raise ValueError(f"{key}: expected python:<module>:<function>")
    function = cast(object, getattr(importlib.import_module(match[1]), match[2]))
    if not callable(function):
        raise ValueError(f"{key}: the configured function is not callable")
    return cast(ItemsFunction, function)


type NewsItemSets = Mapping[str, frozenset[str] | PageNotRead]


def read_news_items(root: Path, pages: tuple[ConsolePage, ...]) -> NewsItemSets:
    """Collect the waiting item keys for each available page."""
    request = NewsRequest(root)
    item_sets: dict[str, frozenset[str] | PageNotRead] = {}
    for page in pages:
        if page.items is None or not isinstance(page.destination, AvailablePage):
            continue
        try:
            item_sets[page.identity] = page.items(request)
        except ITEM_ERRORS as error:
            print(f"review-links news: {page.identity}: {error}", file=sys.stderr)
    return item_sets


@dataclass(frozen=True)
class NewsItemInterval:
    """Retain one collection of item sets for the current refresh interval."""

    pages: tuple[ConsolePage, ...]
    finished_at: float
    item_sets: NewsItemSets

    @property
    def not_read(self) -> tuple[str, ...]:
        return tuple(identity for identity, items in self.item_sets.items() if isinstance(items, PageNotRead))


@dataclass(frozen=True)
class NewsItemsUnread:
    """No news request has collected item sets yet."""


@dataclass(frozen=True)
class NewsAnswer:
    """Name the pages with new items and the pages that have no result yet."""

    new: tuple[str, ...]
    not_read: tuple[str, ...]


class NewsItemCache:
    """Share item sets across the news requests of one server."""

    def __init__(self, root: Path) -> None:
        self._root: Path = root
        self._lock: Lock = Lock()
        self._interval: NewsItemInterval | NewsItemsUnread = NewsItemsUnread()
        self._view: record_store.ListView = record_store.ListView()

    def report(self, pages: tuple[ConsolePage, ...], opened: str, *,
               read_items: Callable[[tuple[ConsolePage, ...]], NewsItemSets]) -> NewsAnswer:
        """Refresh the item sets when due and record what this tab has seen."""
        seconds = conf.read("review_links").number("page_refresh_seconds")
        def collect() -> tuple[record_store.ListView, NewsItemInterval]:
            interval = self._interval
            view = record_store.list_view()
            if (isinstance(interval, NewsItemsUnread) or interval.not_read or interval.pages != pages or self._view != view
                    or monotonic() - interval.finished_at >= seconds):
                item_sets = read_items(pages)
                interval = NewsItemInterval(pages, monotonic(), item_sets)
            return view, interval

        with self._lock:
            self._view, self._interval = record_store.stable_list_read(collect)
            interval = self._interval
            # Finish marking seen before a later collection can supply newer item sets.
            return NewsAnswer(_record_news(self._root, pages, opened, interval.item_sets), interval.not_read)


def news(root: Path, pages: tuple[ConsolePage, ...], opened: str) -> tuple[str, ...]:
    """Collect the current item sets and record what the open page has seen."""
    item_sets = read_news_items(root, pages)
    return _record_news(root, pages, opened, item_sets)


def _read_seen(folder: Path, *, recover_invalid: bool = False) -> dict[str, frozenset[str]]:
    try:
        stored = cast(object, json.loads((folder / SEEN_NAME).read_text(encoding="utf-8")))
        if not isinstance(stored, dict):
            raise ValueError(f"{SEEN_NAME}: expected an object")
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError):
        if recover_invalid:
            return {}
        raise
    return {page: frozenset(str(key) for key in cast(list[object], keys))
            for page, keys in cast(dict[str, object], stored).items() if isinstance(keys, list)}


def _write_seen(folder: Path, seen: dict[str, frozenset[str]]) -> None:
    atomic_file.write_text_atomic(folder / SEEN_NAME, json.dumps(
        {page: sorted(keys) for page, keys in seen.items()}, indent=1) + "\n")


def _unseen_items(seen: Mapping[str, frozenset[str]], scope: str, items: frozenset[str]) -> frozenset[str]:
    return items - seen.get(scope, frozenset())


def item_news(root: Path, scope: str, items: frozenset[str], *, recover_invalid: bool = False) -> frozenset[str]:
    """Read the new rows without changing the seen record."""
    seen = _read_seen(root / change_page.CONSOLE_FOLDER, recover_invalid=recover_invalid)
    return _unseen_items(seen, scope, items)


def seen_items(root: Path, scope: str, first: Callable[[], frozenset[str]], *,
               recover_invalid: bool = False) -> frozenset[str]:
    """Read the seen keys of one scope. The first read of a scope saves the first keys as seen."""
    # The browser token stays unwritten: a cached Studio page records its absence.
    folder = root / change_page.CONSOLE_FOLDER

    def read() -> dict[str, frozenset[str]] | None:
        try:
            return _read_seen(folder)
        except (ValueError, RecursionError):
            # An invalid record has no seen keys, so each current key stays new until a save replaces it.
            if recover_invalid:
                return None
            raise

    if (seen := read()) is None:
        return frozenset()
    if scope in seen:
        return seen[scope]
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with file_lock.exclusive(folder / SEEN_LOCK):
        if (seen := read()) is None:
            return frozenset()
        if scope not in seen:
            seen[scope] = first()
            _write_seen(folder, seen)
        return seen[scope]


def update_seen_items(root: Path, scope: str, update: Callable[[frozenset[str]], frozenset[str]], *,
                      recover_invalid: bool = False) -> None:
    """Read, update and save the seen keys under one lock."""
    folder = change_page.console_folder(root)
    with file_lock.exclusive(folder / SEEN_LOCK):
        seen = _read_seen(folder, recover_invalid=recover_invalid)
        previous = seen.get(scope, frozenset())
        items = update(previous)
        if items != previous:
            seen[scope] = items
            _write_seen(folder, seen)


def remove_delivered_state(root: Path) -> None:
    """Remove the saved state of the retired Delivered page."""
    folder = root / change_page.CONSOLE_FOLDER
    with ExitStack() as version_cleanup:
        _ = version_cleanup.callback((root / ".review-link-version.json.lock").unlink, missing_ok=True)
        _ = version_cleanup.callback((root / ".review-link-version.json").unlink, missing_ok=True)
        if not (folder / SEEN_NAME).exists():
            return
        with file_lock.exclusive(folder / SEEN_LOCK, wait=False) as result:
            if result is file_lock.LockResult.BUSY:
                _ = version_cleanup.pop_all()
                print("review-links Delivered cleanup: the console seen lock is busy", file=sys.stderr)
                return
            seen = _read_seen(folder)
            if seen.pop("delivered", None) is not None:
                _write_seen(folder, seen)


def _record_news(root: Path, pages: tuple[ConsolePage, ...], opened: str,
                 item_sets: NewsItemSets) -> tuple[str, ...]:
    """Record the open page's items and report new items on other pages."""
    folder = change_page.console_folder(root)
    with file_lock.exclusive(folder / SEEN_LOCK):
        seen = _read_seen(folder)
        fresh: list[str] = []
        updated = dict(seen)
        identities = {page.identity for page in pages}
        if "list" in seen and "list" not in identities and "studio" in identities:
            _ = updated.setdefault("studio", updated.pop("list"))
        for identity, items in item_sets.items():
            if isinstance(items, PageNotRead):
                continue
            # A page with no record starts from its current item keys.
            if identity == opened or identity not in updated:
                updated[identity] = items
            elif _unseen_items(updated, identity, items):
                fresh.append(identity)
        if updated != seen:
            _write_seen(folder, updated)
    return tuple(fresh)


def icon_svg(name: str) -> str:
    """Read only the vendored icons used by the console."""
    if name not in ICON_NAMES:
        raise ValueError(f"unsupported console icon: {name}")
    return page_frame.icon_svg(name)


class StudioCount(TypedDict):
    """Report the Studio count and any sources that failed."""

    available: Literal[True]
    count: int
    saved: NotRequired[int]
    stale: NotRequired[bool]
    partial: NotRequired[bool]
    kept_parts: NotRequired[tuple[for_you.ForYouCountPart, ...]]
    unavailable: NotRequired[list[str]]


class UnavailableStudioCount(TypedDict):
    available: Literal[False]
    unavailable: NotRequired[list[str]]


type ForYouPayload = StudioCount | UnavailableStudioCount


def for_you_payload(*, delivery_status: change_page.DeliveryStatus,
                    waiting: Iterable[waiting_presses.WaitingPress] = ()) -> ForYouPayload:
    """Read the count for the console. `saved` is the part of the count that a saved answer already answers."""
    # The badge skips one bad action file and names it; the Review page files its Bug.
    snapshot = for_you.read_for_console(delivery_status=delivery_status)
    count = snapshot.open_count
    unavailable = list(dict.fromkeys(source.source for source in snapshot.unavailable))
    if isinstance(count, for_you.UnavailableOpenCount):
        if unavailable:
            return {"available": False, "unavailable": unavailable}
        return {"available": False}
    actions = snapshot.open_rows
    questions = {(staff.StaffId(target.keeper), target.number) for row in actions if (target := row.question_target) is not None}
    answers: dict[tuple[staff.StaffId, int], frozenset[str]] = {}
    for press in waiting:
        keeper, _, number = press.item.partition("/")
        if number.removeprefix("L").isdecimal():
            place = staff.StaffId(keeper), int(number.removeprefix("L"))
            answers[place] = answers.get(place, frozenset()) | {press.answer}
    studio = the_list.studio_count(count.value, questions, snapshot.members, answers=answers)
    total = studio.total
    saved = studio.saved + sum(
        not answers.get((staff.StaffId(target.keeper), target.number), frozenset[str]()).isdisjoint(("", row.key))
        for row in actions if (target := row.question_target) is not None)
    missing: list[for_you.ForYouCountPart] = []
    if "staff" in unavailable:
        missing.append(for_you.ForYouCountPart.STAFF)
    if studio.incomplete_list:
        missing.append(for_you.ForYouCountPart.LIST)
    if missing:
        previous = count.affected_parts if isinstance(count, for_you.PartialOpenCount) else (
            count.kept_parts if isinstance(count, for_you.StaleOpenCount) else ())
        count = for_you.PartialOpenCount(total, (*previous, *missing))
    payload: StudioCount
    if isinstance(count, for_you.PartialOpenCount):
        payload = {"available": True, "count": total, "stale": True, "partial": True,
                   "kept_parts": count.affected_parts}
    elif isinstance(count, for_you.StaleOpenCount):
        payload = {"available": True, "count": total, "stale": True, "kept_parts": count.kept_parts}
    else:
        payload = {"available": True, "count": total}
    if saved:
        payload["saved"] = saved
    if unavailable:
        payload["unavailable"] = unavailable
    return payload


@dataclass(frozen=True)
class PageOwnerControl:
    shown: staff.StaffRow | page_frame.NoShownOwner
    recipient: str | page_frame.OwnerNewItem


def page_owner_control(page: str, settings: conf.ConfigRead, members: staff.StaffSnapshot) -> PageOwnerControl:
    """Use the Studio owner or the preselected assignee for the New item label."""
    owners = review_submissions.page_owners(page, settings, members)
    routing = review_submissions.new_item_routing(page, settings, members)
    name = next((choice["name"] for choice in routing["assignees"] if choice["id"] == routing["page_assignee"]), "")
    recipient: str | page_frame.OwnerNewItem
    if not routing["recipients"]:
        recipient = page_frame.OwnerNewItem.UNAVAILABLE
    elif page == "studio":
        recipient = page_frame.OwnerNewItem.FOR_SHOWN_OWNER
    elif name:
        recipient = name
    else:
        recipient = page_frame.OwnerNewItem.CHOOSE_RECIPIENT
    shown = owners.shown if isinstance(owners.shown, staff.StaffRow) else page_frame.NoShownOwner()
    return PageOwnerControl(shown, recipient)


def _unavailable_owner_controls(pages: tuple[str, ...], definition: workflow.Definition) -> str:
    """Use the configured owners in the console's unavailable view."""
    if not pages:
        return ""
    try:
        members = staff.local_snapshot()
        settings = conf.read_or_repository("console")
    except (OSError, ValueError):
        return ""
    controls: list[str] = []
    show_dialog = False
    for page in pages:
        if page not in page_frame.OWNER_PAGES:
            continue
        owner = page_owner_control(page, settings, members)
        if isinstance(owner.shown, page_frame.NoShownOwner) and owner.recipient is page_frame.OwnerNewItem.UNAVAILABLE:
            continue
        control = page_frame.owner_control(page, owner.shown, members, recipient=owner.recipient)
        controls.append(f'<div data-unavailable-owner="{page}" hidden>{control}</div>')
        show_dialog |= owner.recipient is not page_frame.OwnerNewItem.UNAVAILABLE
    if not controls:
        return ""
    try:
        dialog = new_item_dialog.render_unavailable_page(definition) if show_dialog else ""
    except conf.Unusable as error:
        print(f"review-links New item limits: {error}", file=sys.stderr)
        return ""
    return '<div class="unavailable-owners">' + "".join(controls) + "</div>" + dialog


def render(pages: tuple[ConsolePage, ...], rebuilds: AvailablePage | UnavailablePage) -> bytes:
    """Render the navigation entries and page frames, with the version of the menu."""
    definition = workflow.read()
    menu = _menu_document(pages, rebuilds, definition)
    content = menu.replace(MENU_VERSION, _document_version(menu), 1)
    unavailable = tuple(page.identity for page in pages if isinstance(page.destination, UnavailablePage))
    if isinstance(rebuilds, UnavailablePage):
        unavailable += ("rebuilds",)
    controls = _unavailable_owner_controls(unavailable, definition)
    content = content.replace("<!-- UNAVAILABLE OWNERS -->", controls)
    if controls:
        content = content.replace("</head>", page_frame.OWNER_STYLE + page_frame.PAGE_SCRIPT_ERRORS + "</head>", 1)
    return content.encode("utf-8")


def menu_version(pages: tuple[ConsolePage, ...], rebuilds: AvailablePage | UnavailablePage) -> str:
    """Name the menu that the server shows now. An open console with another version loads again."""
    return _document_version(_menu_document(pages, rebuilds, workflow.read()))


def _document_version(menu: str) -> str:
    return hashlib.sha256(menu.encode("utf-8")).hexdigest()[:16]


def _menu_document(pages: tuple[ConsolePage, ...], rebuilds: AvailablePage | UnavailablePage,
                   definition: workflow.Definition) -> str:
    """Render the menu without the owner names, which can change while the menu stays the same."""
    entries: list[str] = []
    new_mark = icon_svg("sparkle")
    for page in pages:
        available = isinstance(page.destination, AvailablePage)
        path = page.destination.path if isinstance(page.destination, AvailablePage) else ""
        label = html.escape(page.label)
        quota = available and page.identity == "accounts"
        alerts = available and page.identity == "alerts"
        entries.append(f'<a class="nav-entry" href="?page={page.identity}" data-page="{page.identity}" '
                       + f'data-url="{html.escape(path, quote=True)}" data-title="{html.escape(page.title, quote=True)}" '
                       + f'aria-label="{label}' + ('' if available else ' — Not available') + '"'
                       + (' aria-describedby="nav-quota"' if quota else '')
                       + (' aria-describedby="nav-alerts"' if alerts else '') + '>'
                       + icon_svg(page.icon) + f'<span class="entry-label">{label}'
                       + ('' if available else '<small>Not available</small>') + '</span>'
                       + ('<span class="new-mark" hidden>' + new_mark + '</span>' if available
                          else '<span class="unavailable-dot" aria-hidden="true"></span>')
                       + ('<span id="nav-quota" role="img" aria-label="" hidden></span>' if quota else '')
                       + ('<span id="nav-alerts" role="img" aria-label="" hidden></span>' if alerts else '')
                       # The Studio count is the Needs me count: what stops work now and what waits for nate.
                       + ('<b data-studio-count hidden></b>' if available and page.identity == "studio" else '') + '</a>')
    content = (DOCUMENT.replace("<!-- ENTRIES -->", "\n".join(entries))
               .replace("/* New marks. */", page_frame.NEW_MARK_STYLE)
               .replace("/* Quota tokens. */", console_theme.QUOTA_TOKENS).replace("/* Shell tokens. */", SHELL_TOKENS)
               .replace("/* Tooltip style. */", console_theme.TOOLTIP_STYLE))
    content = content.replace("/* Outage style. */", console_down.STYLE)
    content = content.replace("<!-- OUTAGE -->", console_down.VIEW)
    rebuilds_path = rebuilds.path if isinstance(rebuilds, AvailablePage) else ""
    settings = conf.read("review_links")
    content = content.replace("/* Outage script. */", console_down.script(settings))
    content = content.replace("<!-- REBUILDS -->", f'data-url="{html.escape(rebuilds_path, quote=True)}"')
    content = content.replace("<!-- SHELL -->", f'data-refresh-seconds="{settings.number("page_refresh_seconds")}" '
                              + f'data-frame-retry-seconds="{settings.number("frame_retry_seconds")}" '
                              + f'data-news="/{change_page.CONSOLE_FOLDER}/{NEWS_NAME}" data-menu-version="{MENU_VERSION}"')
    content = content.replace("<!-- REBUILD -->", icon_svg("refresh-cw"))
    content = content.replace("<!-- NEEDS ME -->", html.escape(FOR_YOU_QUERY, quote=True))
    content = content.replace("<!-- SETTINGS -->", '<a class="nav-entry" href="?page=settings" data-page="settings" '
                              + f'data-url="{SETTINGS_PATH}" data-title="Settings" aria-label="Settings">'
                              + SETTINGS_ICON + '<span class="entry-label">Settings</span></a>')
    notifier = NAV_BADGES_SCRIPT
    if any(page.identity == "accounts" and isinstance(page.destination, AvailablePage) for page in pages):
        icons = {level: quota_badge.quota_icon(level)
                 for level in (quota_badge.QuotaLevel.WARNING, quota_badge.QuotaLevel.URGENT)}
        notifier = notifier.replace("/* Quota icons. */ {}", json.dumps(icons))
    if any(page.identity == "alerts" and isinstance(page.destination, AvailablePage) for page in pages):
        notifier = notifier.replace("/* Alert icon. */ ''", json.dumps(page_frame.icon_svg("octagon-alert")))
    content = content.replace("<!-- NAV BADGES SCRIPT -->", notifier)
    content = content.replace("/* Button states. */", page_frame.BUTTON_STATES)
    content = content.replace("<!-- CLOSE -->", icon_svg("panel-left-close"))
    content = content.replace("<!-- OPEN -->", icon_svg("panel-left-open"))
    content = content.replace("<!-- MENU -->", icon_svg("menu") + '<span class="new-mark" id="menu-new" hidden>' + new_mark + '</span>')
    content = content.replace('<script>', '<script>'+save_outbox.SCRIPT+page_frame.DETAIL_END_SCRIPT, 1)
    content = content.replace("__NEEDS_ME_QUERY__", json.dumps(FOR_YOU_QUERY))
    content = content.replace("__STUDIO_CARD_PATH__", json.dumps(new_item_dialog.STUDIO_CARD_PATH))
    content = content.replace("/* Phone query */", PHONE_QUERY)
    return content.replace("<!-- NEEDS ME LABEL -->", html.escape(definition.word(list_records.ItemMark.NEEDS_ME)))


NAV_BADGES_SCRIPT = r'''
function createNavBadges(showNavLabel){
 const entries=document.querySelectorAll('[data-page=studio],[data-mobile-page=studio]');
 const countKey='console.needs-me.count';
 let count=0,saved=0,held=0,nextHeld=0,confirmed=null,stale=false,reading=false,again=false;
 try{
  const last=JSON.parse(localStorage.getItem(countKey));
  if(Number.isSafeInteger(last) && last>=0){count=confirmed=last;stale=true;}
 }catch(_){}
 function draw(){
  // The Studio and the server can hold the same answer. It leaves the count one time.
  const shown=Math.max(0,count-Math.max(held,saved));
  for(const entry of entries){
   const badge=entry.querySelector('[data-studio-count]');
   if(!badge) continue;
   badge.hidden=shown===0;
   badge.textContent=String(shown);
   entry.toggleAttribute('data-stale',stale);
   if(entry.hasAttribute('data-mobile-page')) entry.hidden=shown===0;
  }
  showNavLabel();
 }
 const quota=document.getElementById('nav-quota'),quotaIcons=/* Quota icons. */ {};
 function drawQuota(alert){
  if(!quota || !alert || !['none','warning','urgent'].includes(alert.level) || typeof alert.name!=='string') return;
  quota.hidden=alert.level==='none';
  quota.setAttribute('aria-label',alert.name);
  if(quota.dataset.quotaLevel===alert.level) return;
  quota.dataset.quotaLevel=alert.level;
  quota.innerHTML=quotaIcons[alert.level] || '';
 }
 const alertMark=document.getElementById('nav-alerts'),alertIcon=/* Alert icon. */ '';
 function drawAlerts(alert){
  if(!alertMark || !alert || !['none','warning','urgent'].includes(alert.level) || typeof alert.name!=='string') return;
  alertMark.hidden=alert.level==='none';
  alertMark.setAttribute('aria-label',alert.name);
  if(!alertMark.firstChild) alertMark.innerHTML=alertIcon;
  alertMark.dataset.alertLevel=alert.level;
 }
 // The Studio count adds the For you actions, the Go requests and the items that wait for nate.
 async function refresh(){
  if(reading){again=true;return;}
  if(document.visibilityState!=='visible') return;
  reading=true;again=false;
  try{
   const response=await fetch('/console/for-you.json'+(quota || alertMark ? '?view=console' : ''),{cache:'no-store'});
   const value=await response.json();
   drawQuota(value?.accounts_quota);drawAlerts(value?.alerts);
   if(!response.ok || value?.available!==true || !Number.isSafeInteger(value.count) || value.count<0)
    throw Error('Invalid count.');
   count=value.count;
   saved=Number.isSafeInteger(value.saved) ? value.saved : 0;
   const comparisonOnly=Array.isArray(value.kept_parts) &&
    value.kept_parts.length===1 && value.kept_parts[0]==='rebuild comparison';
   stale=(value.stale===true || value.partial===true) && !comparisonOnly;
   if(!stale){
    confirmed=Math.max(0,count-saved);
    try{localStorage.setItem(countKey,String(confirmed));}catch(_){}
   }
  }catch(error){
   // A failed read shows the last complete count.
   if(confirmed!==null){count=confirmed;saved=0;}
   stale=true;
  }finally{
   reading=false;
   // This read began after the last snapshot, so its count already leaves out the rows that the Studio released.
   if(!again) held=nextHeld;
   draw();
   if(again) refresh();
  }
 }
 addEventListener('message',event=>{
  if(event.origin!==location.origin) return;
  const frame=[...document.querySelectorAll('iframe')].find(item=>item.contentWindow===event.source);
  if(frame && (event.data==='for-you-completed' || (event.data==='accounts-quota-cleared'
      && frame.dataset.consolePage==='accounts'))){
   // The Studio reads its rows that stop work again.
   if(event.data==='for-you-completed')
    document.querySelector('iframe[data-console-page=studio]')?.contentWindow.postMessage(event.data,location.origin);
   refresh();
  }
 });
 // The Studio sends this event when its rows that stop work change. Its held rows leave the count at once.
 document.addEventListener('for-you-snapshot',event=>{
  const value=event.detail?.held;
  nextHeld=Number.isSafeInteger(value) && value>=0 ? value : 0;
  // A released row stays out of the count until a new read, because the last count can still include it.
  held=Math.max(held,nextHeld);
  draw();
  refresh();
 });
 draw();
 return {refresh};
}
'''

_SHELL_LIGHT = ("--nav:#f8f9fc;--page:#fff;--text:#192339;--muted:#525c6e;--border:#e1e5ed;--active:#e8edfd;--accent:#2849a3;"
                "--hover:#edf0f6;--notice:#fdf1dc;--notice-text:#7a4300;--notice-hover:#fae6c3;--scrollbar-thumb:#778399")
_SHELL_DARK = ("--nav:#141b28;--page:#10151e;--text:#e4eaf4;--muted:#a4afc2;--border:#2d3748;--active:#253758;--accent:#c2d4ff;"
               "--hover:#202b3c;--notice:#3a2b12;--notice-text:#ffd28f;--notice-hover:#4a3718;--scrollbar-thumb:#67768f")
_SHELL_CONTRAST = ("--nav:#000000;--page:#000000;--text:#ffffff;--muted:#dedede;--border:#7c7c7c;--active:#1c1c1c;--accent:#8cd2ff;"
                   "--hover:#1c1c1c;--notice:#2a2000;--notice-text:#ffe08a;--notice-hover:#3a2d00;--scrollbar-thumb:var(--text)")
SHELL_TOKENS = console_theme.palette(_SHELL_LIGHT, _SHELL_DARK, _SHELL_CONTRAST, scheme=True)

DOCUMENT = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>Hana console</title>
<style>
/* Quota tokens. */
/* Shell tokens. */
/* Tooltip style. */
:root{font:14px/1.5 system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
--bg:var(--page);--card:var(--nav);--line:var(--border);--ink:var(--text);--ink-2:var(--muted);--ink-3:var(--muted)}
*{box-sizing:border-box}body{margin:0;background:var(--page);color:var(--text);overflow:hidden}
.shell{display:grid;grid-template-columns:/* Page list width */ minmax(0,1fr);height:100vh;height:100dvh}
.shell.collapsed{grid-template-columns:72px minmax(0,1fr)}
.sidebar{background:var(--nav);border-right:1px solid var(--border);display:flex;flex-direction:column;
min-width:0;min-height:0;z-index:3;scrollbar-color:var(--scrollbar-thumb) var(--nav)}
.brand{height:80px;flex:none;display:flex;align-items:center;gap:12px;padding:0 20px;border-bottom:1px solid var(--border)}
h1{font-size:16px;letter-spacing:-.3px;margin:0;font-weight:650;white-space:nowrap;flex:1}
button,a{-webkit-tap-highlight-color:transparent}button{font:inherit}
.toggle{border:0;border-radius:8px;background:transparent;color:var(--muted);width:36px;height:36px;
display:grid;place-items:center;cursor:pointer;flex:none;padding:8px}
svg{width:20px;height:20px;flex:none}.open-icon{display:none}
nav{padding:22px 12px 12px;flex:1;display:flex;flex-direction:column;gap:6px}
@media(max-height:756px){.sidebar{overflow-y:auto}}
.nav-entry{position:relative;display:flex;gap:12px;align-items:center;min-height:46px;padding:11px 14px;border-radius:9px;
color:var(--muted);text-decoration:none;font-weight:550;white-space:nowrap}
.nav-entry:hover{background:var(--hover);color:var(--text)}
.entry-label{display:grid}.entry-label small{font-size:10px;font-weight:400;color:var(--muted)}
.nav-entry[aria-current=page]{background:var(--active);color:var(--accent)}
.nav-entry[aria-current=page]:before{content:"";position:absolute;left:-12px;top:13px;bottom:13px;width:3px;background:var(--accent);border-radius:0 3px 3px 0}
:focus-visible{outline:2px solid var(--accent);outline-offset:3px}
.unavailable-dot{width:6px;height:6px;border-radius:50%;background:var(--muted);margin:0 4px 0 auto}
/* New marks. */
.collapsed .new-mark{position:absolute;top:7px;left:33px;margin:0}.collapsed .new-mark svg{width:11px;height:11px}
#nav-quota{display:grid;place-items:center;margin-left:auto}
#nav-quota svg{width:19px;height:19px;display:block}
#nav-quota[data-quota-level=warning]{color:var(--warning)}#nav-quota[data-quota-level=urgent]{color:var(--error)}
.collapsed #nav-quota{position:absolute;top:6px;left:31px;margin:0}.collapsed #nav-quota svg{width:13px;height:13px}
#nav-alerts{display:grid;place-items:center;margin-left:auto}#nav-alerts svg{width:19px;height:19px;display:block}
#nav-alerts[data-alert-level=warning]{color:var(--warning)}#nav-alerts[data-alert-level=urgent]{color:var(--error)}
.collapsed #nav-alerts{position:absolute;top:6px;left:31px;margin:0}.collapsed #nav-alerts svg{width:13px;height:13px}
.toggle{position:relative}#menu-new{position:absolute;top:4px;right:4px;left:auto;margin:0}#menu-new svg{width:11px;height:11px}
.tooltip{display:none;position:absolute;left:calc(100% + 10px);top:50%;transform:translateY(-50%);pointer-events:none}
.collapsed .brand{padding:0 18px}.collapsed .entry-label,.collapsed .unavailable-dot{display:none}
.collapsed .brand h1{position:absolute;width:1px;height:1px;clip-path:inset(50%);overflow:hidden;white-space:nowrap}
.collapsed .nav-entry{padding:13px 14px}.collapsed .open-icon{display:block}.collapsed .close-icon{display:none}
#nav-tooltip{display:block;position:fixed;left:var(--label-left);top:clamp(16px,var(--label-top),calc(100% - 16px));white-space:nowrap}
.workspace{grid-column:2;display:flex;flex-direction:column;min-width:0;min-height:0}
.frame-area{flex:1;min-height:0;position:relative}
.frame-area iframe{position:absolute;inset:0;display:block;border:0;width:100%;height:100%;background:var(--page)}
.frame-area iframe[hidden]{display:block!important;visibility:hidden;pointer-events:none}
/* Outage style. */
#page-unavailable{height:100%}
#page-unavailable #review-new-item .new-item-page-capture{display:none}
.unavailable-owners{position:absolute;inset:16px 24px auto;display:flex;justify-content:flex-end}
.unavailable-owners>[data-unavailable-owner]{min-width:0}
.empty{height:100%;display:grid;place-content:center;text-align:center;padding:24px;color:var(--muted)}
.empty h3{font-size:20px;color:var(--text);margin:0 0 8px}.empty p{max-width:30ch;margin:0}
.rebuild-slot{position:fixed;left:0;bottom:0;width:/* Page list width */;padding:12px;z-index:4}.collapsed .rebuild-slot{width:72px}
.rebuild-link{position:relative;display:flex;gap:12px;align-items:center;width:100%;min-height:46px;padding:11px 14px;border:0;border-radius:9px;
background:var(--notice);color:var(--notice-text);font-weight:600;text-align:left;text-decoration:none;cursor:pointer}
.rebuild-link[aria-current=page]{box-shadow:inset 0 0 0 2px var(--notice-text)}
.rebuild-link .entry-label{min-width:0;overflow-wrap:anywhere}.rebuild-link .tooltip{white-space:nowrap}
.rebuild-link:hover{background:var(--notice-hover)}.rebuild-count{display:none}
.collapsed .rebuild-link .entry-label{display:none}
.collapsed .rebuild-count{display:grid;place-items:center;position:absolute;top:5px;left:28px;min-width:17px;height:17px;padding:0 4px;
border-radius:9px;background:var(--notice-text);color:var(--notice);font-size:11px;font-weight:700}
.collapsed .rebuild-link:hover .tooltip,.collapsed .rebuild-link:focus .tooltip{display:block}
[hidden]{display:none!important}.dismiss,.mobile-header{display:none}
@media /* Phone query */{.shell,.shell.collapsed{display:flex;flex-direction:column}
.mobile-header{height:56px;flex:none;display:flex;align-items:center;gap:12px;padding:0 12px;
background:var(--nav);border-bottom:1px solid var(--border);z-index:4}
.mobile-needs-me{display:flex;align-items:center;gap:6px;flex:none;min-height:36px;margin-left:auto;padding:5px 8px;
border-radius:9px;background:var(--hover);color:var(--text);font-size:12px;font-weight:600;text-decoration:none}
.mobile-needs-me[aria-current=page],.mobile-needs-me:hover{background:var(--active);color:var(--accent)}
.collapsed .mobile-needs-me [data-studio-count]{position:static}
.sidebar{position:fixed;inset:56px auto 0 0;width:/* Page list width */;box-shadow:10px 0 32px #0002;overflow-y:auto}
.sidebar .brand,.collapsed .sidebar{display:none}
.workspace{flex:1;width:100%}
.shell:not(.collapsed) .dismiss{display:block;position:fixed;inset:56px 0 0;border:0;background:#0003;z-index:2}
.rebuild-slot,.collapsed .rebuild-slot{position:static;order:1;width:auto;padding:0;border-top:1px solid var(--border);background:var(--nav)}
.rebuild-slot:has(>[hidden]){display:none}
.rebuild-link,.collapsed .rebuild-link{width:auto;max-width:none;margin:12px}
.collapsed .rebuild-link .entry-label{display:inline}.collapsed .rebuild-count,.collapsed .rebuild-link .tooltip{display:none!important}}
/* Button states. */
.rebuild-slot{display:none!important}
.nav-bottom{margin-top:auto}
[data-studio-count]{margin-left:auto;min-width:23px;padding:0 5px;line-height:23px;border-radius:999px;
 background:var(--accent);color:var(--nav);text-align:center;font-size:12px;font-weight:700}
[data-stale] [data-studio-count]{outline:1px dotted var(--accent);outline-offset:2px}
.collapsed [data-studio-count]{position:absolute;top:4px;right:4px;min-width:17px;line-height:17px;font-size:10px}
</style></head><body>
<div class="shell" id="console-shell" <!-- SHELL -->>
<header class="mobile-header"><button class="toggle" id="mobile-nav-toggle" type="button"
aria-controls="console-nav" aria-expanded="false" aria-label="Open navigation"><!-- MENU --></button><h1>Hana console</h1>
<a class="mobile-needs-me" href="<!-- NEEDS ME -->" data-mobile-page="studio" hidden>
<span><!-- NEEDS ME LABEL --></span><b data-studio-count></b></a></header>
<aside class="sidebar"><div class="brand"><h1>Hana console</h1>
<button class="toggle" id="nav-toggle" type="button" aria-controls="console-nav" aria-expanded="true" aria-label="Collapse navigation">
<span class="close-icon"><!-- CLOSE --></span><span class="open-icon"><!-- OPEN --></span></button></div>
<nav id="console-nav" aria-label="Console pages"><!-- ENTRIES -->
<div class="nav-bottom"><!-- SETTINGS --></div></nav></aside>
<span class="tooltip" id="nav-tooltip" aria-hidden="true" hidden></span>
<div class="rebuild-slot"><a class="rebuild-link" id="rebuild-link" href="?page=rebuilds" data-page="rebuilds"
<!-- REBUILDS --> data-title="Rebuilds needed" hidden><!-- REBUILD --><span class="entry-label" id="rebuild-label"></span>
<span class="rebuild-count" id="rebuild-count" aria-hidden="true"></span><span class="tooltip" id="rebuild-tooltip" aria-hidden="true"></span></a></div>
<button class="dismiss" id="nav-dismiss" type="button" aria-label="Collapse navigation" tabindex="-1"></button>
<main class="workspace">
<div class="frame-area">
<section id="page-unavailable" hidden>
<div class="empty"><h3>Not available</h3><p>This page is not available. Try another page or open a new console link.</p></div>
<!-- UNAVAILABLE OWNERS --></section></div></main>
</div>
<!-- OUTAGE -->
<script>
<!-- NAV BADGES SCRIPT -->
(() => {
  const shell = document.getElementById('console-shell');
  /* Outage script. */
  const toggle = document.getElementById('nav-toggle');
  const mobileToggle = document.getElementById('mobile-nav-toggle');
  const phone = matchMedia('/* Phone query */');
  const entries = [...document.querySelectorAll('.nav-entry')];
  const sidebar = document.querySelector('.sidebar');
  const mobileNeedsMe = document.querySelector('[data-mobile-page=studio]');
  const tooltip = document.getElementById('nav-tooltip');
  let hoveredEntry, keyboardEntry;
  function showNavLabel() {
    const entry = keyboardEntry || hoveredEntry || document.activeElement;
    if (phone.matches || !shell.classList.contains('collapsed') || !entry?.matches('.nav-entry:not([hidden])')) {
      tooltip.hidden = true;
      return;
    }
    const bounds = entry.getBoundingClientRect(), viewport = sidebar.getBoundingClientRect();
    const middle = (bounds.top + bounds.bottom) / 2;
    tooltip.hidden = middle < viewport.top || middle > viewport.bottom;
    if (tooltip.hidden) return;
    const label = entry.querySelector('.entry-label').firstChild.textContent;
    const suffix = !entry.dataset.url ? ' · Not available'
      : entry.querySelector('.new-mark:not([hidden])') ? ' · New' : '';
    tooltip.textContent = label + suffix;
    tooltip.style.setProperty('--label-left', (viewport.right + 10) + 'px');
    tooltip.style.setProperty('--label-top', middle + 'px');
  }
  for (const entry of entries) {
    entry.addEventListener('pointerenter', () => { hoveredEntry = entry; keyboardEntry = undefined; showNavLabel(); });
    entry.addEventListener('pointerleave', () => { hoveredEntry = undefined; showNavLabel(); });
    entry.addEventListener('focus', () => {
      if (entry.matches(':focus-visible')) keyboardEntry = entry;
      showNavLabel();
    });
    entry.addEventListener('blur', () => { keyboardEntry = undefined; showNavLabel(); });
  }
  sidebar.addEventListener('scroll', showNavLabel);
  addEventListener('resize', showNavLabel);
  const rebuildLink = document.getElementById('rebuild-link');
  // The rebuild link opens its page as a navigation entry does, so it is one of the pages.
  const pages = [...entries, rebuildLink];
  const pageLinks = [...pages, mobileNeedsMe];
  const linkPage = link => link.dataset.page ?? link.dataset.mobilePage;
  const frameArea = document.querySelector('.frame-area');
  const unavailable = document.getElementById('page-unavailable');
  const unavailableOwners = unavailable.querySelectorAll('[data-unavailable-owner]');
  const unavailableScreenshot = unavailable.querySelector('input[name="include_page"]');
  if (unavailableScreenshot) unavailableScreenshot.defaultChecked = false;
  // Each opened page keeps a live frame, so a page keeps its filter, card, scroll and typed text.
  const frames = new Map();
  const frameNavigation = new WeakMap();
  const placeKey = identity => 'at.' + identity;
  const studioEntry = entries.find(entry => entry.dataset.page === 'studio');
  const storageKey = 'admin-console.navigation-collapsed';
  let desktopCollapsed = false;
  try { desktopCollapsed = localStorage.getItem(storageKey) === 'true'; } catch (_) {}
  let collapsed = phone.matches || desktopCollapsed;
  function collapse(value, save = false) {
    collapsed = value;
    shell.classList.toggle('collapsed', value);
    toggle.setAttribute('aria-expanded', String(!value));
    toggle.setAttribute('aria-label', value ? 'Expand navigation' : 'Collapse navigation');
    mobileToggle.setAttribute('aria-expanded', String(!value));
    mobileToggle.setAttribute('aria-label', value ? 'Open navigation' : 'Close navigation');
    document.querySelector('.workspace').inert = phone.matches && !value;
    if (phone.matches && value && sidebar.contains(document.activeElement)) mobileToggle.focus();
    showNavLabel();
    if (save && !phone.matches) {
      desktopCollapsed = value;
      try { localStorage.setItem(storageKey, String(value)); } catch (_) {}
    }
  }
  function validPlace(entry, stored, oldPath = '') {
    const base = entry.dataset.url;
    if (!base || !stored?.trim()) return;
    try {
      const target = new URL(stored, location.href);
      // Accept the page path and the Studio card path for Studio.
      const path = new URL(base, location.href).pathname;
      if (target.origin === location.origin && (target.pathname === path || target.pathname === oldPath)) {
        return path + target.search + target.hash;
      }
      if (target.origin === location.origin && entry.dataset.page === 'studio' &&
          target.pathname === __STUDIO_CARD_PATH__) {
        return target.pathname + target.search;
      }
    } catch (_) {}
  }
  const placeOf = (entry, stored) => validPlace(entry, stored) ?? entry.dataset.url;
  function studioPlace(url) {
    if (!studioEntry || entries.some(entry => entry.dataset.page === 'list')) return false;
    const params = url.searchParams;
    const openStudio = params.get('page') === 'list';
    const oldKey = placeKey('list');
    const key = placeKey('studio');
    if (!openStudio && !params.has(oldKey)) return false;
    const listPlace = validPlace(studioEntry, params.get(oldKey), '/console/list.html');
    if (openStudio) {
      params.set('page', 'studio');
      const requested = listPlace ?? validPlace(studioEntry, params.get(key));
      const place = requested ?? (frames.has('studio') ? '' : studioEntry.dataset.url);
      if (place) params.set(key, place);
      else params.delete(key);
    } else if (listPlace && !params.has(key)) {
      params.set(key, listPlace);
    }
    params.delete(oldKey);
    return true;
  }
  function record(entry) {
    let place;
    try {
      const frame = frames.get(entry.dataset.page);
      if (!frameNavigation.get(frame)?.canRecord()) return;
      const child = frame.contentWindow;
      const at = child.location;
      place = placeOf(entry, at.pathname + at.search + at.hash);
    } catch (_) { return; }
    const url = new URL(location.href);
    if (place === entry.dataset.url) url.searchParams.delete(placeKey(entry.dataset.page));
    else url.searchParams.set(placeKey(entry.dataset.page), place);
    history.replaceState(history.state, '', url);
  }
  function frameFor(entry) {
    let frame = frames.get(entry.dataset.page);
    if (frame) return frame;
    frame = document.createElement('iframe');
    frame.dataset.consolePage = entry.dataset.page;
    frame.hidden = true;
    frame.consoleLinkHandler = openFrameLink;
    const savedPlace = () => placeOf(entry, new URL(location.href).searchParams.get(placeKey(entry.dataset.page)));
    const target = savedPlace();
    let pendingPlace, readyDocument, retry;
    let reloading = false;
    const recordPlace = () => record(entry);
    function applyPlace() {
      const doc = frame.contentDocument;
      if (!pendingPlace || !doc || doc !== readyDocument || reloading) return;
      const child = frame.contentWindow;
      const place = pendingPlace;
      pendingPlace = undefined;
      if (typeof child.consoleNavigate === 'function' && child.location.pathname === new URL(place, location.href).pathname) {
        child.consoleNavigate(place);
      } else {
        reloading = true;
        child.history.replaceState(null, '', place);
        child.location.reload();
      }
    }
    function connectDocument() {
      const doc = frame.contentDocument;
      if (!doc || doc === readyDocument) return;
      clearTimeout(retry);
      readyDocument = doc;
      reloading = false;
      doc.addEventListener('click', openFrameLink);
      if (entry.dataset.page === 'studio') {
        doc.addEventListener('console-document-ready', event => {
          const card = event.target;
          if (card.matches?.('[data-list-review-dialog] iframe')) {
            card.contentDocument?.addEventListener('click', openFrameLink);
          }
        }, true);
      }
      frame.contentWindow.addEventListener('hashchange', recordPlace);
      if (pendingPlace) applyPlace();
      else record(entry);
    }
    frameNavigation.set(frame, {
      request(place) {
        pendingPlace = place;
        applyPlace();
      },
      canRecord() {
        const doc = frame.contentDocument;
        return !pendingPlace && !reloading && doc === readyDocument;
      }
    });
    frame.addEventListener('console-document-ready', connectDocument);
    const slowLoad = outage.watchLoad();
    frame.addEventListener('load', () => {
      clearTimeout(slowLoad);
      let loaded = false;
      try { loaded = frame.contentWindow.location.origin === location.origin; } catch (_) {}
      if (!loaded) {
        outage.check();
        // Retry a browser error page at the latest place.
        clearTimeout(retry);
        retry = setTimeout(() => {
          frame.src = pendingPlace || savedPlace();
          pendingPlace = undefined;
        }, Number(shell.dataset.frameRetrySeconds) * 1000);
        return;
      }
      connectDocument();
    });
    frame.src = target;
    frames.set(entry.dataset.page, frame);
    frameArea.prepend(frame);
    return frame;
  }
  addEventListener('message', event => {
    if (event.origin !== location.origin || event.data !== 'console-place') return;
    const entry = pages.find(item => frames.get(item.dataset.page)?.contentWindow === event.source);
    if (entry) record(entry);
  });
  // The server keeps what each page held when it was last open, so every browser shows the same marks.
  const marked = entries.filter(entry => entry.querySelector('.new-mark'));
  const labels = new Map(marked.map(entry => [entry, entry.getAttribute('aria-label')]));
  const menuNew = document.getElementById('menu-new');
  let fresh = new Set(), unsaved = '';
  function showNews() {
    marked.forEach(entry => {
      // A page whose seen-save failed keeps its mark, so the failure shows (docs/console_pages.md).
      const value = fresh.has(entry.dataset.page) && (!entry.hasAttribute('aria-current') || entry.dataset.page === unsaved);
      entry.querySelector('.new-mark').hidden = !value;
      entry.setAttribute('aria-label', labels.get(entry) + (value ? ' — New items' : ''));
    });
    menuNew.hidden = !marked.some(entry => !entry.querySelector('.new-mark').hidden);
    showNavLabel();
  }
  // A new menu loads when no page holds typed words, an open dialog or a send without a result.
  // The address keeps the open page and its place.
  const pageWork = new WeakMap();
  function watchWork(view) {
    const doc = view.document;
    if (pageWork.has(doc)) return;
    const work = {sends: 0, typed: new Set()};
    pageWork.set(doc, work);
    const send = view.fetch;
    const countedSend = async request => {
      work.sends++;
      try { return await send.apply(view, request); }
      finally { work.sends--; }
    };
    view.fetch = (...request) => {
      const method = String(request[1]?.method ?? request[0]?.method ?? 'GET').toUpperCase();
      return outage.watch(method === 'GET' || method === 'HEAD' ? send.apply(view, request) : countedSend(request));
    };
    doc.addEventListener('input', event => work.typed.add(event.target), true);
    doc.addEventListener('load', event => { if (event.target.tagName === 'IFRAME') watchFrame(event.target); }, true);
    doc.querySelectorAll('iframe').forEach(watchFrame);
  }
  function watchFrame(frame) {
    try { if (frame.contentDocument) watchWork(frame.contentWindow); } catch (_) {}
  }
  function hasWords(field) {
    if (!field.isConnected) return false;
    if (field.isContentEditable) return field.textContent.trim() !== '';
    if (!field.matches('textarea, input:not([type=checkbox], [type=radio], [type=button], [type=submit], [type=range])')) return false;
    // The address restores a [data-reload-safe] field, so its text is a draft only while it has focus.
    if (field.hasAttribute('data-reload-safe') && field !== field.ownerDocument.activeElement) return false;
    return field.value !== '' && field.value !== field.defaultValue;
  }
  function holdsWork(view) {
    const doc = view.document, work = pageWork.get(doc);
    if (work?.sends || [...work?.typed ?? []].some(hasWords)) return true;
    if (doc.sendActive?.() || doc.hasUnresolvedImagePaste?.() || view.pageHoldsInput?.()) return true;
    return [...doc.querySelectorAll('iframe')].some(frame => {
      try { return Boolean(frame.contentDocument) && holdsWork(frame.contentWindow); } catch (_) { return false; }
    });
  }
  watchWork(window);
  const menuKey = 'console.menu-load';
  let newMenu = '', menuTimer;
  function checkMenu(version) {
    let loaded = '';
    try {
      if (sessionStorage.getItem(menuKey) === shell.dataset.menuVersion) sessionStorage.removeItem(menuKey);
      loaded = sessionStorage.getItem(menuKey);
    } catch (_) {}
    // A load that did not give the new menu does not repeat.
    newMenu = version && version !== shell.dataset.menuVersion && version !== loaded ? version : '';
    clearInterval(menuTimer);
    if (!newMenu) return;
    menuTimer = setInterval(loadMenu, 1000);
    loadMenu();
  }
  function loadMenu() {
    const current = pages.find(entry => entry.hasAttribute('aria-current'));
    const frame = frames.get(current?.dataset.page);
    if (frame && !frameNavigation.get(frame).canRecord() || holdsWork(window)) return;
    clearInterval(menuTimer);
    if (frame) record(current);
    try { sessionStorage.setItem(menuKey, newMenu); } catch (_) { return; }
    location.reload();
  }
  async function loadNews() {
    const current = pages.find(entry => entry.hasAttribute('aria-current'));
    if (!current?.dataset.url || document.visibilityState !== 'visible') return;
    // Rebuilds do not have news marks.
    // Linux browsers count a covered window as visible, so only a focused window marks its page seen.
    const opened = current === rebuildLink || !document.hasFocus()
      ? '' : current.dataset.page;
    try {
      const response = await fetch(shell.dataset.news, {method: 'POST', cache: 'no-store',
        body: new URLSearchParams({open: opened})});
      if (!response.ok) throw new Error('HTTP ' + response.status);
      const news = await response.json();
      // A page with no result yet keeps its mark.
      fresh = new Set([...news.new, ...(news.not_read ?? []).filter(page => fresh.has(page))]);
      checkMenu(news.menu);
      unsaved = '';
    } catch (_) {
      unsaved = opened;
    }
    showNews();
  }
  function select(identity, navigate = false) {
    const selected = pages.find(entry => entry.dataset.page === identity) || entries.find(entry => !entry.hidden);
    if (!selected) return;
    pageLinks.forEach(entry => {
      if (linkPage(entry) === selected.dataset.page) entry.setAttribute('aria-current', 'page');
      else entry.removeAttribute('aria-current');
    });
    const title = selected.dataset.title;
    document.title = 'Hana console · ' + title;
    const url = new URL(location.href);
    url.searchParams.set('page', selected.dataset.page);
    history.replaceState(history.state, '', url);
    const path = selected.dataset.url;
    frames.forEach((frame, page) => { if (page !== selected.dataset.page) frame.hidden = true; });
    unavailable.hidden = Boolean(path);
    unavailableOwners.forEach(owner => { owner.hidden = owner.dataset.unavailableOwner !== selected.dataset.page; });
    if (path) {
      const opened = frames.has(selected.dataset.page);
      const frame = frameFor(selected);
      frame.title = title;
      if (frame.hidden) {
        frame.hidden = false;
        // A page that paused its refresh while hidden loads an update at once; a new page loads anyway.
        if (opened) frame.contentWindow.postMessage('console-shown', location.origin);
      }
    }
    // Opening a page clears its mark at once; the server records the open page.
    showNews();
    loadNews();
    if (navigate && phone.matches) collapse(true);
  }
  function openConsolePlace(entry, destination, navigate = true) {
    const identity = entry.dataset.page;
    const key = placeKey(identity);
    const requested = destination.searchParams.get(key);
    if (requested && entry.dataset.url) {
      const place = placeOf(entry, requested);
      const url = new URL(location.href);
      url.searchParams.set(key, place);
      history.replaceState(history.state, '', url);
      frameNavigation.get(frames.get(identity))?.request(place);
    }
    select(identity, navigate);
  }
  function openFrameLink(event) {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const link = event.target.closest?.('a[target="_top"][href]');
    if (!link || link.hasAttribute('download')) return;
    const url = new URL(link.href);
    if (url.origin !== location.origin || url.pathname !== '/console/') return;
    studioPlace(url);
    const identity = url.searchParams.get('page');
    // The server opens an address whose page has no entry, such as an old Review link.
    const entry = pages.find(page => page.dataset.page === identity);
    if (!entry) return;
    event.preventDefault();
    openConsolePlace(entry, url);
  }
  document.addEventListener('click', openFrameLink);
  collapse(collapsed);
  pageLinks.forEach(entry => entry.addEventListener('click', event => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    const current = new URL(location.href);
    const page = linkPage(entry);
    const place = current.searchParams.get(placeKey(page));
    // The phone Needs me link opens the Needs me list of the Studio.
    if (entry === mobileNeedsMe && studioEntry) openConsolePlace(studioEntry, new URL(entry.href, location.href));
    else if (page === 'studio' && studioEntry && place && new URL(place, location.href).pathname === __STUDIO_CARD_PATH__) {
      current.searchParams.set(placeKey('studio'), studioEntry.dataset.url);
      openConsolePlace(studioEntry, current);
    } else select(page, true);
  }));
  toggle.addEventListener('click', () => collapse(!collapsed, true));
  mobileToggle.addEventListener('click', () => {
    collapse(!collapsed);
    if (!collapsed) (entries.find(entry => !entry.hidden && entry.hasAttribute('aria-current')) || entries.find(entry => !entry.hidden))?.focus();
  });
  phone.addEventListener('change', () => collapse(phone.matches || desktopCollapsed));
  document.getElementById('nav-dismiss').addEventListener('click', () => collapse(true, true));
  document.addEventListener('keydown', event => {
    if (document.getElementById('console-down').open) event.stopImmediatePropagation();
  }, true);
  document.addEventListener('keydown', event => { if (event.key === 'Escape') collapse(true, true); });
  // Space outside a control goes to the open page, so a page such as Builds can pause without a click in its frame first.
  document.addEventListener('keydown', event => {
    if (event.code !== 'Space' || event.repeat || event.ctrlKey || event.metaKey || event.altKey) return;
    if (event.target.closest?.('input, textarea, select, button, summary, [contenteditable]')) return;
    const frame = [...frames.values()].find(candidate => !candidate.hidden);
    if (!frame) return;
    event.preventDefault();
    frame.contentWindow.postMessage('console-space', location.origin);
  });
  let rebuildTimer;
  async function loadRebuilds() {
    if (!rebuildLink.dataset.url || !frames.get('rebuilds') || frames.get('rebuilds').hidden || document.visibilityState !== 'visible') return;
    try {
      const response = await fetch(rebuildLink.dataset.url, {cache: 'no-store'});
      if (!response.ok) return;
      const parsed = new DOMParser().parseFromString(await readCompleteDetail(response), 'text/html').querySelector('[data-rebuilds]');
      if (!parsed) return;
      const count = Number(parsed.dataset.count);
      rebuildLink.hidden = count === 0;
      rebuildLink.setAttribute('aria-label', parsed.dataset.label);
      document.getElementById('rebuild-label').textContent = parsed.dataset.label;
      document.getElementById('rebuild-tooltip').textContent = parsed.dataset.label;
      document.getElementById('rebuild-count').textContent = String(count);
      // The open Rebuilds page shows the same read, so it needs no refresh of its own.
      const shown = frames.get(rebuildLink.dataset.page)?.contentDocument?.querySelector('[data-rebuilds]');
      if (shown) shown.replaceWith(shown.ownerDocument.importNode(parsed, true));
    } catch (_) {}
  }
  const badges = createNavBadges(showNavLabel);
  const start = new URL(location.href);
  // The For you page left the console. Its old links open the Needs me list of the Studio (List 3193).
  if (start.searchParams.get('page') === 'for-you' && studioEntry) {
    const needsMe = new URLSearchParams(__NEEDS_ME_QUERY__);
    for (const [name, value] of needsMe) start.searchParams.set(name, value);
    history.replaceState(history.state, '', start);
  }
  if (studioPlace(start)) history.replaceState(history.state, '', start);
  select(start.searchParams.get('page'));
  function refresh() { loadRebuilds(); loadNews(); badges.refresh(); }
  function scheduleRebuilds() {
    clearInterval(rebuildTimer);
    if (document.visibilityState === 'visible') rebuildTimer = setInterval(refresh, Number(shell.dataset.refreshSeconds) * 1000);
  }
  document.addEventListener('visibilitychange', () => { scheduleRebuilds(); refresh(); });
  addEventListener('focus', refresh);
  refresh();
  scheduleRebuilds();
})();
</script></body></html>
""".replace("/* Page list width */", console_theme.PAGE_LIST_WIDTH)
