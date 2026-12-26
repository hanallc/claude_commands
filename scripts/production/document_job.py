"""Launch, record, and recover document jobs."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

from scripts.accounts import accounts
from scripts.agents import remote
from scripts.astra import astra_work, host_diagnostics
from scripts.herdr import pane_reader, herdr, herdr_types, pane_launch, worker_panes
from scripts.lib import atomic_file, conf, file_lock, models_registry, process_start, transcripts, unit_runs
from scripts.message import session_send
from scripts.production import plan_write, staff, worker_admission
from scripts.production.development_roles import document_job_caller_kind, is_test_kind
from scripts.production.document_callers import SessionAddress, SessionCaller, StaffCaller
from scripts.whoami import quota_state

if TYPE_CHECKING:
    from scripts.production import worker
    from scripts.agents import member_launch


def caller_address(caller: staff.DocumentJobCaller) -> SessionAddress | StaffCaller:
    """Give the address that the brief saves."""
    return caller.address if isinstance(caller, SessionCaller) else StaffCaller()


def verified_document_job_caller(record: staff.StaffSnapshot, native: str) -> staff.DocumentJobCaller:
    """Name the caller before reading or starting a document job."""
    if not native:
        raise worker_admission.AdmissionRefused(
            "The native ID of this session is not readable. Run the command again outside the sandbox.")
    row = record.by_current_session(native)
    if row is not None:
        owner = staff.resolve_native_owner(record, native)
        if not isinstance(owner, (staff.StaffOwner, staff.LegacyOwner)):
            raise worker_admission.AdmissionRefused(
                f"Document jobs require a verified producer, showrunner or unit. {staff.DOCUMENT_JOB_STAFF_HELP}")
        if document_job_caller_kind(owner.row.kind):
            return owner.row
    family: staff.NativeFamily = "codex" if os.environ.get("CODEX_THREAD_ID") == native else "claude"
    # A test session keeps the test account.
    return SessionCaller(SessionAddress(family, native),
                         "test_worker" if row is not None and is_test_kind(row.kind) else "session")


def job_command(brief: astra_work.DocumentBrief) -> str:
    """The command that continues a saved job or prints its result."""
    return f"~/.claude/scripts/direct/assign.sh --role {brief.role} --request-id {shlex.quote(brief.request_id)}"


def saved_job_folder(caller: staff.StaffId, request_id: str) -> Path:
    """Find the receipt folder. A behavior review uses its run folder as the request ID."""
    folder = Path(request_id)
    if folder.is_absolute() and folder.parent == unit_runs.ASTRA_RUN_ROOT.resolve():
        return folder
    return astra_work.job_folder(astra_work.document_job_id(caller, request_id))


def document_request(role: staff.DocumentJobRole, document: Path, focus: str, plan_paths: tuple[str, ...]) -> str:
    """Write the request of a designer or reviewer command."""
    asked = f"\nThe caller asks you to focus on: {focus}\n" if focus else ""
    if role == "designer":
        return f"""You are designing one document for the person or agent who asked: {document}
{asked}
Read the document if it exists. Read the files that it names and the files that the design changes.
Write the full design in the document. A reader who has not seen it before must be able to act on it.

Judge correctness first, then simplicity, then speed, then polish.

Do not build or run tests. Write only these files: {", ".join(plan_paths)}.

Your final message tells what you wrote. Then it lists each open question and each choice that the reader must check."""
    access = ("Do not build or run tests. Write only these files with the plan tools: " + ", ".join(plan_paths) + "."
              if plan_paths else "Only read. Do not build, run tests, or change, create or delete any file.")
    return f"""You are reviewing one document for the person or agent who asked: {document}
{asked}
Read the document in full. Read the files it names where they bear on what it claims, and check
those claims against them.

Review it for:
1. Clarity: could a reader who has not seen it before act on it?
2. Correctness: is what it says true of the code, files and facts it names?
3. Gaps: what does the work need that it leaves out?
4. Risks: what could go wrong if it is followed as written?
5. What you would change.

Judge correctness first, then simplicity, then speed, then polish.

{access}

Your final message is the review. Start with a short verdict paragraph. Then list findings, most
important first. Each finding names where it is (the section heading, or a file path with a line
number), what is wrong or missing, why it matters, and the change you would make."""


def outcome_exit_code(status: Literal["completed", "interrupted"]) -> int:
    return 0 if status == "completed" else 1


def explicit_astra_review_settings() -> models_registry.LaunchSettings:
    """Resolve the model and effort of the behavior review in the registry."""
    settings = models_registry.requested_model("gpt-6-astra", "xhigh", models_registry.preview_snapshot())
    if settings.kind != "codex":
        raise ValueError("The behavior review requires Codex.")
    return settings


def require_explicit_profile(profile: astra_work.JobProfile) -> None:
    """Refuse a saved behavior review that has a different profile."""
    if (profile.family, profile.model, profile.effort, profile.service_tier) != explicit_astra_review_settings():
        raise ValueError("The saved profile does not match the behavior review profile. "
                         + "Restore the model and effort of the saved job in config/models.conf. Then repeat the behavior check.")


def _document_job_account(settings: models_registry.LaunchSettings, *, test_account: bool) -> member_launch.ConfiguredLaunch:
    from scripts.agents import member_launch

    if test_account:
        return member_launch.document_job_account(settings)
    return member_launch.live_worker_account(settings)


def document_job_profile(role: staff.DocumentJobRole, name: str, *, explicit_astra: bool = False,
                         test_account: bool = True) -> astra_work.JobProfile:
    if explicit_astra:
        settings = explicit_astra_review_settings()
    else:
        configuration = models_registry.current_launch_snapshot()
        selected = models_registry.resolve_profile(role, name, "", "", "", configuration)
        settings = selected.settings
    account = _document_job_account(settings, test_account=test_account).account
    return astra_work.JobProfile(settings.kind, settings.model, settings.effort, settings.service_tier, account.label)


def document_job_launch_options(job: astra_work.DocumentJob, folder: Path, *,
                                caller_kind: staff.Kind) -> tuple[dict[str, str], list[str]]:
    _, environment, arguments = _document_job_launch(job, folder, caller_kind)
    return environment, arguments


def _role_servers(job: astra_work.DocumentJob, folder: Path, caller_kind: staff.Kind) -> dict[str, str]:
    servers: dict[str, str] = {}
    if job.brief.role == "reviewer":
        servers[host_diagnostics.SERVER_NAME] = host_diagnostics.codex_config()
    if job.brief.role == "designer" or plan_write.producer_job(job, caller_kind):
        servers[plan_write.SERVER_NAME] = plan_write.codex_config(folder)
    return servers


def _enabled_servers(checkout: Path, arguments: list[str], environment: dict[str, str]) -> list[str]:
    from scripts.agents import member_launch
    from scripts.lib.agent_program import resolve_program

    config = conf.read("direct")
    timeout = config.number("pane_agent_start_seconds")
    failure = "Codex could not read the MCP server list."
    invalid = f"{failure} Its output was not a JSON server list."
    try:
        program = resolve_program(tool="codex", environment=environment, include_home_installation=False)
        command = member_launch.codex_command([*arguments, "mcp", "list", "--json"],
                                              program=program, environment=environment)
        result = subprocess.run(command.argv, cwd=checkout, env=command.environment,
                                capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"{failure} It took longer than {timeout:g} seconds.") from error
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise ValueError(f"{failure} {error}") from error
    if result.returncode:
        detail = (result.stderr.strip() or "No error message").splitlines()[-1].removesuffix(".")
        raise ValueError(f"{failure} It exited with status {result.returncode}: {detail}.")
    try:
        servers = cast(object, json.loads(result.stdout))
    except ValueError as error:
        raise ValueError(invalid) from error
    if not isinstance(servers, list):
        raise ValueError(invalid)
    enabled: list[str] = []
    for server in cast(list[object], servers):
        match server:
            case {"name": str(name), "enabled": True}:
                enabled.append(name)
            case {"enabled": False}:
                continue
            case _:
                raise ValueError(invalid)
    return enabled


def _disable_server(name: str) -> str:
    key = name
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        key = json.dumps(name, ensure_ascii=False).replace("\x7f", r"\u007f")
    return f"mcp_servers.{key}.enabled=false"


def restrict_servers(home: Path, checkout: Path, arguments: list[str], keep: set[str]) -> None:
    """Disable inherited servers for this launch and verify the final server list."""
    from scripts.lib import nix_env

    loaded = nix_env.ensure(checkout)
    if isinstance(loaded, nix_env.Refused):
        raise ValueError(str(loaded))
    environment = {**loaded.env, "CODEX_HOME": str(home)}
    for name in _enabled_servers(checkout, arguments, environment):
        if name not in keep:
            arguments.extend(("-c", _disable_server(name)))
    enabled = _enabled_servers(checkout, arguments, environment)
    if sorted(enabled) != sorted(keep):
        names = ", ".join(sorted(keep))
        others = ", ".join(name for name in enabled if name not in keep)
        noun = "server" if len(keep) == 1 else "servers"
        failure = f"The Codex account must enable only the {names} {noun}."
        if others:
            raise ValueError(f"{failure} Still on: {others}. Remove them from the account config.toml.")
        raise ValueError(f"{failure} Check the {names} setting in the account config.toml.")


def _server_disable(setting: str, keep: set[str]) -> bool:
    key = setting.removeprefix("mcp_servers.").removesuffix(".enabled=false")
    if key.startswith('"'):
        try:
            key = cast(str, json.loads(key))
        except ValueError:
            return False
    return key not in keep and setting == _disable_server(key)


def _document_job_launch(job: astra_work.DocumentJob, folder: Path,
                         caller_kind: staff.Kind, *, target: str = "") -> tuple[astra_work.JobProfile, dict[str, str], list[str]]:
    from scripts.agents import member_launch
    from scripts.hooks import codex_hooks

    profile = job.profile
    settings = models_registry.LaunchSettings(profile.family, profile.model, profile.effort, profile.service_tier)
    configured = _document_job_account(settings, test_account=is_test_kind(caller_kind))
    if target and target != configured.account.label:
        if is_test_kind(caller_kind):
            raise ValueError("The destination must be the current test account. Select that account and repeat the move.")
        configured = replace(configured, account=accounts.numbered_account_label(target, profile.family))
    profile = replace(profile, account=configured.account.label)
    selected = accounts.configured_launch_account(configured)
    home = (selected.dir if isinstance(selected, accounts.NamedAccount) else selected.home).resolve()
    checkout = Path(job.brief.checkout)
    try:
        hook = codex_hooks.document_job_hooks(folder, home, checkout, profile.family)
    except codex_hooks.HookError as error:
        raise ValueError(str(error)) from error
    if profile.family == "claude":
        key = "CLAUDE_CONFIG_DIR"
        tools = "Read,Grep,Glob,Edit,Write" if job.brief.role == "designer" else worker_panes.CLAUDE_REVIEW_TOOLS
        permission = "acceptEdits" if job.brief.role == "designer" else "plan"
        arguments = [*configured.arguments(), "--permission-mode", permission, "--tools", tools,
                     "--setting-sources", "user", "--settings", str(hook), "--strict-mcp-config",
                     "--mcp-config", worker_panes.CLAUDE_REVIEW_MCP, "--disable-slash-commands", "-n", job.name]
    else:
        key = "CODEX_HOME"
        context_path = folder / "context.md"
        documents: list[str] = []
        for name in ("full-brief.md", "documents.md"):
            source = folder / name
            if source.is_file():
                documents.append(source.read_text(encoding="utf-8"))
        servers = _role_servers(job, folder, caller_kind)
        options = [word for setting in servers.values() for word in ("-c", setting)]
        if documents:
            context = "\n\n".join(documents)
            _ = atomic_file.create_text_atomic(context_path, context)
            if context_path.read_text(encoding="utf-8") != context:
                raise ValueError("The saved document job context changed.")
            options.extend(("-c", f"model_instructions_file={json.dumps(str(context_path))}"))
        arguments = member_launch.codex_command(options, settings=settings, sandbox="read-only",
                                                 trust_folder=checkout).arguments
        restrict_servers(home, checkout, arguments, set(servers))
    return profile, {key: str(home), member_launch.DOCUMENT_JOB_ENV: str(folder)}, arguments


def verify_document_job_policy(job: astra_work.DocumentJob, folder: Path, account_home: str, environment: dict[str, str],
                               arguments: list[str], *, caller_kind: staff.Kind) -> None:
    from scripts.agents import member_launch
    profile = job.profile
    key = "CLAUDE_CONFIG_DIR" if profile.family == "claude" else "CODEX_HOME"
    if environment.get(key) != account_home or environment.get(member_launch.DOCUMENT_JOB_ENV) != str(folder):
        raise ValueError("The native client did not select the saved account home.")
    required = {"--model": profile.model}
    if profile.family == "codex":
        required.update({"--sandbox": "read-only",
                         "--ask-for-approval": "never"})
        context = folder / "context.md"
        if context.is_file() and f"model_instructions_file={json.dumps(str(context))}" not in arguments:
            raise ValueError("The native client did not select the saved document job context.")
        settings = _role_servers(job, folder, caller_kind)
        keep = set(settings)
        servers: list[str] = []
        for arg in arguments:
            option = arg.removeprefix("--config=").removeprefix("-c").lstrip(" =")
            key = option.partition("=")[0].strip().strip("\"'")
            if key in ("approval_policy", "approvals_reviewer", "default_tools_approval_mode"):
                raise ValueError(f"The Codex document job cannot set {key} globally.")
            if option.startswith(("mcp_servers", '"mcp_servers"', "'mcp_servers'")):
                servers.append(arg)
        if (any(servers.count(setting) != 1 or ("-c", setting) not in zip(arguments, arguments[1:])
                for setting in settings.values())
                or any(not _server_disable(arg, keep) for arg in servers if arg not in settings.values())):
            names = ", ".join(settings)
            raise ValueError(f"The {job.brief.role} requires only the {names} server{'' if len(keep) == 1 else 's'} for this job.")
        if f"model_reasoning_effort={json.dumps(profile.effort)}" not in arguments:
            raise ValueError("The native client did not select the job's effort.")
    else:
        required.update({"--effort": profile.effort,
                         "--permission-mode": "acceptEdits" if job.brief.role == "designer" else "plan",
                         "--tools": "Read,Grep,Glob,Edit,Write" if job.brief.role == "designer" else worker_panes.CLAUDE_REVIEW_TOOLS,
                         "--setting-sources": "user", "--settings": str(folder / "job-settings.json"),
                         "--mcp-config": worker_panes.CLAUDE_REVIEW_MCP})
        if "--strict-mcp-config" not in arguments:
            raise ValueError("The native client did not select the job's tool policy.")
    for flag, selected in required.items():
        if [arguments[index + 1] for index, value in enumerate(arguments[:-1]) if value == flag] != [selected]:
            raise ValueError(f"The native client did not select the required {flag}.")


def _job_pending_path(job_id: str) -> Path:
    return astra_work.document_jobs_root() / "pending" / job_id


def configured_job_profile(brief: astra_work.DocumentBrief, caller: staff.DocumentJobCaller, *,
                           explicit_astra: bool) -> astra_work.JobProfile:
    if is_test_kind(caller.kind):
        return document_job_profile(brief.role, brief.profile_name, explicit_astra=explicit_astra)
    return document_job_profile(brief.role, brief.profile_name, explicit_astra=explicit_astra, test_account=False)


def require_job_start(family: staff.NativeFamily) -> None:
    """Check that a new job can open its pane. Call this before a request reserves its paths."""
    if quota_state.no_worker_mode():
        raise ValueError(quota_state.NO_WORKER_START)
    if held := worker_panes.start_hold(lambda: family):
        raise ValueError(held.refusal())
    pane = os.environ.get("HERDR_PANE_ID", "")
    if not pane or isinstance(herdr.Herdr(herdr.shared_session()).pane_row(pane), pane_reader.NoPane):
        raise ValueError("The document job has no caller pane.")


def open_document_job(folder: Path, brief: astra_work.DocumentBrief, caller: staff.DocumentJobCaller, *,
                      explicit_astra: bool = False,
                      selected_profile: astra_work.JobProfile | conf.UseConfiguredValue = conf.UseConfiguredValue.CURRENT,
                      ) -> astra_work.DocumentJob:
    """Save the request and brief before the native launcher can start."""
    try:
        profile = astra_work.read_document_job(folder).profile
    except FileNotFoundError:
        profile = (configured_job_profile(brief, caller, explicit_astra=explicit_astra)
                   if selected_profile is conf.UseConfiguredValue.CURRENT else selected_profile)
    else:
        if explicit_astra:
            require_explicit_profile(profile)
    if brief.role == "reviewer" and brief.plan_paths and profile.family == "claude":
        raise ValueError("Claude reviewers cannot use --paths. Select a Codex reviewer.")
    job = astra_work.reserve_document_job(folder, brief, profile)
    guide = (Path(__file__).resolve().parents[2] / "config/designer.md").read_text(encoding="utf-8") if brief.role == "designer" else ""
    producer = plan_write.producer_job(job, caller.kind)
    writable = brief.role == "designer" or (producer and bool(brief.plan_paths))
    task = "Produce a high-end design." if brief.role == "designer" else "This job asks for a high end review."
    task += " Edit only the named plan paths." if writable else " Use read-only access."
    context = json.dumps({"caller": brief.caller, "documents": [item.path for item in brief.documents],
                          "allowed_plan_paths": brief.plan_paths, "prior_findings": brief.prior_findings,
                          "rulings": brief.rulings, "nate_decisions": brief.nate_decisions}, indent=2)
    if job.profile.family == "codex" and writable:
        task += " Edit them with the plan_write tools write_plan and edit_plan. These tools work in the read-only sandbox."
    if producer:
        task += (" Send staff messages with the plan_write tool send_message."
                 " If a question blocks the work, send it and end the turn without the DONE line."
                 " The answer arrives as a user message."
                 " If a reminder arrives before the answer, end the turn without the DONE line again."
                 " Use the DONE line only when the work is complete.")
    if job.profile.family == "codex" and brief.documents:
        documents_path = folder / "documents.md"
        bodies: list[str] = []
        for item in brief.documents:
            if item.digest == "absent":
                continue
            content = Path(item.path).read_bytes()
            if hashlib.sha256(content).hexdigest() != item.digest:
                raise ValueError("A document revision changed before launch.")
            bodies.append(f"{item.path}\n{content.decode('utf-8')}")
        if bodies:
            documents = "\n\n".join(bodies)
            _ = atomic_file.create_text_atomic(documents_path, documents)
            if documents_path.read_text(encoding="utf-8") != documents:
                raise ValueError("The saved document job inputs changed.")
            task += " Use the named documents supplied with this prompt."
    finish = f"End your final reply with DONE {job.id}.\nPut the marker on a line by itself. Omit the period.\n"
    header = ""
    request = brief.prompt
    if request.startswith("<!-- astra_work "):
        heading, _, request = request.partition("\n")
        header = heading + "\n"
    prompt = f"{header}{task}\n\n{context}\n\n{guide}\n\n{request}\n\n{finish}"
    if len(prompt.encode("utf-8")) > 32_768:
        full_brief = folder / "full-brief.md"
        _ = atomic_file.create_text_atomic(full_brief, prompt)
        if full_brief.read_text(encoding="utf-8") != prompt:
            raise ValueError("The saved full document job brief changed.")
        instruction = ("Use the full job brief supplied with this prompt." if job.profile.family == "codex"
                       else f"Read the full job brief in {full_brief}.")
        prompt = f"{header}{instruction}\n{finish}"
    brief_path = folder / "brief.md"
    _ = atomic_file.create_text_atomic(brief_path, prompt)
    if brief_path.read_text(encoding="utf-8") != prompt:
        raise ValueError("The saved document job brief changed.")
    return start_document_job(folder, caller)


@dataclass(frozen=True)
class DocumentJobMove:
    active: staff.ActiveDocumentJob
    target: str
    stop: Callable[[staff.ActiveDocumentJob], None]


def move_document_job(move: DocumentJobMove, caller: staff.StaffRow) -> astra_work.DocumentJobClient:
    """Restart the saved brief in its pane on the destination account."""
    pending = _job_pending_path(move.active.binding.job_id)
    invalid = "The document job pointer or destination is invalid. Check the saved job folder and select a numbered account."
    try:
        folder = Path(pending.read_text(encoding="utf-8").strip())
    except OSError as error:
        raise ValueError(invalid) from error
    if not folder.is_absolute() or folder.resolve() != folder or not move.target:
        raise ValueError(invalid)
    job = start_document_job(folder, caller, move=move)
    if not isinstance(job.launch, astra_work.DocumentJobClient) or job.profile.account != move.target:
        raise ValueError("The document job did not restart on the destination account. Repeat the move to retry the restart.")
    return job.launch


def _bound_worker(record: staff.StaffSnapshot, job: astra_work.DocumentJob) -> staff.StaffRow | None:
    return next((row for row in record.rows if row.name == job.name
                 and isinstance(row.job_binding, staff.DocumentJobBinding)
                 and row.job_binding.job_id == job.id and row.reports_to(staff.StaffId(job.brief.caller))), None)


def _bind_client(folder: Path, job: astra_work.DocumentJob, caller: staff.DocumentJobCaller,
                 attempt: astra_work.JobLaunchUnproved, client: herdr.Herdr, pane: str,
                 bound: staff.StaffRow | None) -> astra_work.JobBriefSubmitting | None:
    row = client.pane_row(pane)
    if isinstance(row, pane_reader.NoPane) or not (terminal := row.get("terminal_id")):
        return None
    if attempt.terminal and terminal != attempt.terminal:
        raise ValueError(f"The document job terminal changed before the move. {staff.DOCUMENT_JOB_STAFF_HELP}")
    if job.profile.family == "codex" and not row.get("session_id"):
        info = pane_reader.json_object(client.result("pane", "process-info", "--pane", pane).get("process_info"), "job process")
        owner = pane_reader.foreground_pane_owner(info)
        if not isinstance(owner, pane_reader.ProvedCodexForeground):
            return None
        _ = worker_panes.first_turn_session(client, pane, terminal)
    observed = client.foreground_launch(pane, job.profile.family)
    native = staff.native_id(observed.process.current_identity)
    if Path(observed.cwd).resolve() != Path(job.brief.checkout):
        raise ValueError("The native client started in a different checkout.")
    verify_document_job_policy(job, folder, attempt.account_home, observed.process.environment, observed.arguments,
                               caller_kind=caller.kind)
    submitting = astra_work.JobBriefSubmitting(attempt.host, attempt.started_at, attempt.herdr_session,
        attempt.account_home, native, pane, terminal, "", observed.pid, observed.process.started)
    proof = staff.NativeOwnerStart(job.profile.family, attempt.host, datetime.fromisoformat(attempt.started_at))
    home = staff.SessionHome(Path(attempt.account_home))
    if bound is not None:
        _ = staff.update_current_session(bound.current_session, native, home=home, expected_owner=bound, owner_start=proof)
    elif isinstance(caller, staff.StaffRow) and isinstance(job.brief.caller_address, StaffCaller):
        _ = staff.publish_document_job(caller, native, job.name, home, proof, job.id, job.brief.role)
    return submitting


def start_document_job(folder: Path, caller: staff.DocumentJobCaller, *, move: DocumentJobMove | None = None) -> astra_work.DocumentJob:
    """Start the native job once. Publish its owner before sending the brief if the caller has a staff row."""
    from scripts.lib import nix_env

    with file_lock.exclusive(folder / "document-job.lock"):
        job = astra_work.read_document_job(folder)
        previous = job.launch
        target = job.profile.account if isinstance(previous, astra_work.JobLaunchUnproved) and previous.pane else ""
        if move is not None:
            if (job.id != move.active.binding.job_id or job.brief.caller != caller.id
                    or not isinstance(job.outcome, astra_work.JobStillRunning)
                    or isinstance(previous, astra_work.JobLaunchNotStarted)
                    or (isinstance(previous, astra_work.DocumentJobClient)
                        and previous.native_id != move.active.owner.native_session)
                    or not staff.same_worktree_host(previous.host, remote.local_machine())):
                raise ValueError(f"The document job changed before the move. {staff.DOCUMENT_JOB_STAFF_HELP}")
            target = move.target
            if isinstance(previous, astra_work.DocumentJobClient):
                if job.profile.account == target:
                    return job
                job = replace(job, launch=astra_work.JobLaunchNotStarted())
            elif job.profile.account != target and not previous.not_sent:
                # Prove the intermediate owner without sending it the brief.
                client = herdr.Herdr(previous.herdr_session)
                intermediate = _bind_client(folder, job, caller, previous, client, previous.pane, move.active.owner.row)
                if intermediate is None:
                    return job
                active = staff.resolve_document_job(staff.snapshot(), intermediate.native_id)
                if not isinstance(active, staff.ActiveDocumentJob) or active.binding.job_id != job.id:
                    raise ValueError(f"The document job changed before the move. {staff.DOCUMENT_JOB_STAFF_HELP}")
                move = replace(move, active=active)
                previous = intermediate
                job = replace(job, launch=astra_work.JobLaunchNotStarted())
        if isinstance(previous, astra_work.JobLaunchUnproved) and previous.not_sent:
            if not staff.same_worktree_host(previous.host, remote.local_machine()):
                return job
            job = replace(job, launch=astra_work.JobLaunchNotStarted())
        if isinstance(job.outcome, astra_work.DocumentJobOutcome) or isinstance(job.launch, astra_work.JobLaunchProved):
            return job
        if isinstance(caller, SessionCaller) and isinstance(job.brief.caller_address, StaffCaller):
            raise ValueError(f"The caller of the document job must have its staff row. {staff.DOCUMENT_JOB_STAFF_HELP}")
        if isinstance(job.launch, astra_work.JobBriefSubmitting):
            return _recover_document_brief(folder, job, job.launch)
        if isinstance(job.launch, astra_work.JobLaunchNotStarted):
            if not target:
                require_job_start(job.profile.family)
            checkout = Path(job.brief.checkout)
            for revision in job.brief.documents if not target else ():
                if astra_work.job_input_revision(checkout, folder, revision.path) != revision:
                    raise ValueError("A document revision changed before launch.")
            profile, environment, arguments = _document_job_launch(job, folder, caller.kind, target=target)
            prepared = herdr.prepare_agent_environment(str(checkout), environment)
            if isinstance(prepared, nix_env.Refused):
                raise ValueError(str(prepared))
            config = conf.read("direct")
            destination: herdr.SplitPane | herdr.ExistingPane
            if target:
                assert isinstance(previous, (astra_work.DocumentJobClient, astra_work.JobLaunchUnproved))
                client = herdr.Herdr(previous.herdr_session)
                source = client.pane_row(previous.pane)
                if isinstance(source, pane_reader.NoPane) or source.get("terminal_id") != previous.terminal:
                    raise ValueError(f"The document job terminal changed before the move. {staff.DOCUMENT_JOB_STAFF_HELP}")
                if move is not None and isinstance(previous, astra_work.DocumentJobClient):
                    move.stop(move.active)
                destination = herdr.ExistingPane(previous.pane, previous.terminal)
                for marker in ("turn-ended", "nudge-submitted"):
                    (folder / marker).unlink(missing_ok=True)
            else:
                client = herdr.Herdr(herdr.shared_session())
                destination = herdr.SplitPane(os.environ["HERDR_PANE_ID"], "right", config.number("worker_split_ratio"), job.name)
            account_key = "CODEX_HOME" if job.profile.family == "codex" else "CLAUDE_CONFIG_DIR"
            attempt = astra_work.JobLaunchUnproved(remote.local_machine(), datetime.now(timezone.utc).isoformat(),
                                                  client.session, environment[account_key])
            if isinstance(destination, herdr.ExistingPane):
                attempt = replace(attempt, pane=destination.pane, terminal=destination.terminal)
            job = replace(job, profile=profile, launch=attempt)
            pending = _job_pending_path(job.id)
            pending.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_file.write_text_atomic(pending, str(folder) + "\n", new_file_mode=0o600)
            astra_work.write_document_job(folder, job)
            # Publish the uncertainty before the native launch can start.
            launched = herdr.launch_prepared_agent(client.session, destination, prepared, job.profile.family,
                arguments, herdr.NoOpeningPrompt(), int(config.number("pane_agent_start_seconds") * 1000), agent=job.name)
            if isinstance(launched.outcome, herdr.AgentNotStarted):
                if target and launched.outcome.state == "not_sent":
                    job = replace(job, launch=replace(attempt, not_sent=True))
                elif not launched.pane and launched.outcome.state == "not_sent":
                    job = replace(job, launch=astra_work.JobLaunchNotStarted())
                elif launched.outcome.reason == str(herdr.AgentExited(client.session, launched.pane)):
                    # Herdr sends the startup exit as an AgentNotStarted reason.
                    job = replace(job, outcome=astra_work.DocumentJobOutcome(
                        "interrupted", "The document job client exited during startup.", f"document-job:{job.id}"))
                astra_work.write_document_job(folder, job)
                if isinstance(job.launch, astra_work.JobLaunchNotStarted):
                    pending.unlink(missing_ok=True)
                return job
            if isinstance(launched.outcome, herdr.PromptNotSubmitted):
                return job
            pane = launched.pane
        else:
            attempt = job.launch
            if not staff.same_worktree_host(attempt.host, remote.local_machine()):
                return job
            home = Path(attempt.account_home)
            retry = f"Run `{job_command(job.brief)}`."
            if is_test_kind(caller.kind):
                profile = job.profile
                settings = models_registry.LaunchSettings(profile.family, profile.model, profile.effort, profile.service_tier)
                selected = accounts.configured_launch_account(_document_job_account(settings, test_account=True))
                test_home = selected.dir if isinstance(selected, accounts.NamedAccount) else selected.home
                if home != test_home.resolve():
                    raise ValueError(f"The saved document job home does not match the {profile.family} test account "
                                     + f"{selected.label}. Restore the original test account. {retry}")
            pending = _job_pending_path(job.id)
            if (not home.is_absolute() or home.resolve() != home or not pending.is_file()
                    or pending.read_text(encoding="utf-8").strip() != str(folder)):
                raise ValueError(f"The document job has no matching launch record. Restore the saved pointer at {pending}. {retry}")
            client = herdr.Herdr(attempt.herdr_session)
            matches = [row for row in client.panes() if row.get("label") == job.name]
            if len(matches) != 1:
                return job
            pane = matches[0]["pane_id"]
        bound = move.active.owner.row if move else None
        if move is None and isinstance(previous, astra_work.JobLaunchUnproved):
            bound = _bound_worker(staff.snapshot(), job)
        submitting = _bind_client(folder, job, caller, attempt, client, pane, bound)
        if submitting is None:
            return job
        native, terminal = submitting.native_id, submitting.terminal
        prompt = (folder / "brief.md").read_text(encoding="utf-8")
        def save_submission() -> None:
            current = client.pane_row(pane)
            if isinstance(current, pane_reader.NoPane) or current.get("terminal_id") != terminal:
                raise ValueError("The native terminal changed before the brief.")
            astra_work.write_document_job(folder, replace(job, launch=submitting))

        tracked = herdr.TrackedPromptSubmission(save_submission)
        try:
            client.prompt(pane, prompt, target=native, on_submission=tracked)
        except (OSError, ValueError, subprocess.SubprocessError, herdr_types.HerdrFailure):
            if not tracked.may_have_submitted:
                astra_work.write_document_job(folder, job)
            raise
        return _prove_document_brief(folder, job, submitting)


def _document_transcript(job: astra_work.DocumentJob, client: astra_work.DocumentJobClient) -> Path | None:
    home = Path(client.account_home)
    if not home.is_absolute() or home.resolve() != home:
        return None
    codex = job.profile.family == "codex"
    root = (home / ("sessions" if codex else "projects")).resolve()
    pattern = f"*{client.native_id}.jsonl" if codex else f"{client.native_id}.jsonl"
    if client.session_store:
        store = Path(client.session_store)
        if not store.is_relative_to(home) and not store.is_relative_to(root):
            return None
        if store.resolve() != store:
            return None
        candidates = transcripts.transcript_paths(store, pattern)
    else:
        candidates = transcripts.transcript_paths(root, f"**/{pattern}" if codex else f"*/{pattern}")
    paths = {path for path in candidates if path.is_file() and path.resolve() == path and path.stat().st_nlink == 1}
    return paths.pop() if len(paths) == 1 else None


def _saved_transcript(folder: Path, job: astra_work.DocumentJob,
                      launch: astra_work.DocumentJobClient | astra_work.JobLaunchUnproved, *,
                      preserve: bool = False) -> Path | None:
    if not isinstance(launch, astra_work.DocumentJobClient):
        return None
    archive = folder / "transcript"
    if preserve and (source := _document_transcript(job, launch)) is not None:
        archive.mkdir(mode=0o700, exist_ok=True)
        saved = archive / transcripts.uncompressed_path(source).name
        try:
            with transcripts.open_transcript(source) as stream:
                content = stream.read()
        except FileNotFoundError:
            pass
        else:
            atomic_file.write_bytes_atomic(saved, content, mode=0o600)
            return saved
    paths = list(archive.glob("*.jsonl"))
    return paths[0] if len(paths) == 1 else None


def _client_still_running(launch: astra_work.DocumentJobClient) -> bool:
    current = process_start.process_start(launch.pid)
    if isinstance(current, process_start.Unreadable):
        return True
    return isinstance(current, process_start.Started) and (
        not launch.process_started or current.start == launch.process_started
    )


def _idle_limit_reached(launch: astra_work.JobLaunchLocation, transcript: Path | None = None) -> bool:
    last_activity = datetime.fromisoformat(launch.started_at)
    if transcript is not None:
        try:
            last_activity = max(last_activity, datetime.fromtimestamp(transcript.stat().st_mtime, timezone.utc))
        except FileNotFoundError:
            pass
    minutes = conf.read("production").value("document_job_idle_limit_minutes", conf.positive_whole)
    return datetime.now(timezone.utc) >= last_activity + timedelta(minutes=minutes)


def _try_nudge(folder: Path, job: astra_work.DocumentJob, launch: astra_work.DocumentJobClient,
               client: herdr.Herdr, *, reply_seen: bool) -> None:
    marker = folder / "nudge-submitted"
    if marker.exists() or not (reply_seen or (folder / "turn-ended").exists()):
        return
    readiness = client.readiness(launch.pane)
    if not readiness["agent_status"].idle or not readiness["interactive_ready"]:
        return
    prompt = f"Finish the document job with your reply. End your final reply with DONE {job.id}."
    tracked = herdr.TrackedPromptSubmission(lambda: _record_nudge(marker))
    client.prompt(launch.pane, prompt, target=launch.native_id, on_submission=tracked)


def _record_nudge(marker: Path) -> None:
    _ = atomic_file.create_text_atomic(marker, "submitted\n")


def _prove_document_brief(folder: Path, job: astra_work.DocumentJob,
                          client: astra_work.JobBriefSubmitting) -> astra_work.DocumentJob:
    path = _document_transcript(job, client)
    if path is None:
        return replace(job, launch=client)
    launch = astra_work.JobLaunchProved(client.host, client.started_at, client.herdr_session, client.account_home,
        client.native_id, client.pane, client.terminal, str(path.parent), client.pid, client.process_started)
    proved = replace(job, launch=launch)
    astra_work.write_document_job(folder, proved)
    return proved


def _recover_document_brief(folder: Path, job: astra_work.DocumentJob,
                            client: astra_work.JobBriefSubmitting) -> astra_work.DocumentJob:
    from scripts.production import worker

    if not staff.same_worktree_host(client.host, remote.local_machine()):
        return job
    source = _document_transcript(job, client)
    if source is not None:
        receipt = _document_reply_receipt(folder, job, source)
        if isinstance(receipt, (worker.DispatchSubmitted, worker.DispatchComplete, worker.DispatchAwaitingReply)):
            return _prove_document_brief(folder, job, client)
    return job


def document_job_at_stop(folder: Path) -> astra_work.DocumentJob:
    """Read the launch after any current brief submission has finished."""
    with file_lock.exclusive(folder / "document-job.lock"):
        job = astra_work.read_document_job(folder)
        if isinstance(job.launch, astra_work.JobBriefSubmitting):
            return _recover_document_brief(folder, job, job.launch)
        return job


def save_document_job_outcome(folder: Path, native: str, reply: str, *, interrupted: bool = False) -> bool:
    """Record the first outcome for the verified native job."""
    with file_lock.exclusive(folder / "document-job.lock"):
        job = astra_work.read_document_job(folder)
        if not isinstance(job.launch, astra_work.JobLaunchProved) or job.launch.native_id != native:
            return False
        if not interrupted and reply.rstrip().splitlines()[-1:] != [f"DONE {job.id}"]:
            if isinstance(job.outcome, astra_work.JobStillRunning):
                if reply.strip():
                    atomic_file.write_text_atomic(folder / "partial-reply.md", reply, new_file_mode=0o600)
                _ = atomic_file.create_text_atomic(folder / "turn-ended", "incomplete\n")
            return False
        if isinstance(job.outcome, astra_work.JobStillRunning):
            outcome = astra_work.DocumentJobOutcome("interrupted" if interrupted else "completed", reply, f"document-job:{job.id}")
            astra_work.write_document_job(folder, replace(job, outcome=outcome))
        return True


def document_job_reply(folder: Path, job: astra_work.DocumentJob, native: str, transcript: str) -> str:
    """Read the reply after the saved prompt from the job's native transcript."""
    from scripts.production import worker

    if not isinstance(job.launch, astra_work.JobLaunchProved) or job.launch.native_id != native:
        return ""
    source = Path(transcript)
    if source != _document_transcript(job, job.launch):
        return ""
    receipt = _document_reply_receipt(folder, job, source)
    return receipt.reply if isinstance(receipt, worker.DispatchComplete) else ""


def _document_reply_receipt(folder: Path, job: astra_work.DocumentJob, source: Path) -> (
    worker.DispatchNotSubmitted | worker.DispatchSubmitted | worker.DispatchComplete | worker.DispatchEvidenceUnknown | worker.DispatchAwaitingReply
):
    from scripts.production import worker

    question = (folder / "brief.md").read_text(encoding="utf-8")
    completion = worker.DoneReply(job.id)
    exact = worker.transcript_receipt(worker_admission.transcript_entries(source, set()), question, completion).receipt
    if (job.profile.family == "claude" and isinstance(exact, worker.DispatchNotSubmitted)
            or (folder / "nudge-submitted").is_file() and not isinstance(exact, worker.DispatchComplete)):
        # Claude can wrap the prompt. The matching DONE proves submission in this transcript.
        entries = worker_admission.transcript_entries(source, set())
        fallback = worker.transcript_receipt(entries, worker.DispatchPrompt(job.id), completion).receipt
        if isinstance(fallback, worker.DispatchComplete) or (
                isinstance(exact, worker.DispatchNotSubmitted) and isinstance(fallback, worker.DispatchSubmitted)):
            return fallback
    return exact


def _capture_document_job_usage(folder: Path, job: astra_work.DocumentJob,
                                launch: astra_work.DocumentJobClient | astra_work.JobLaunchUnproved,
                                outcome: astra_work.DocumentJobOutcome) -> None:
    from scripts.production import worker
    from scripts.usage import collect

    started = datetime.fromisoformat(launch.started_at)
    native = launch.native_id if isinstance(launch, astra_work.DocumentJobClient) else f"startup-exit:{job.id}"
    usage_job = collect.DocumentUsageJob(job.id, launch.host, job.brief.role, job.profile.family, native, started)
    status = collect.JobUsageOutcome.COMPLETED if outcome.status == "completed" else collect.JobUsageOutcome.INTERRUPTED
    try:
        saved = collect.read_job_usage(job.id)
    except FileNotFoundError:
        saved = None
    if saved is None:
        source = _saved_transcript(folder, job, launch)
        measurements = [
            event for event in collect.read_file(launch.host, source, job.profile.family, 0)
            if isinstance(event, collect.Turn) and event.agent == usage_job.agent
        ] if source is not None else []
        complete = (source is not None and outcome.status == "completed"
                    and isinstance(_document_reply_receipt(folder, job, source), worker.DispatchComplete)
                    and collect.document_usage_complete(source, job.profile.family, {turn.key for turn in measurements}))
        capture = (collect.CompleteJobUsage() if complete
                   else collect.UnmeasuredJobInterval(started, datetime.now(timezone.utc)))
        saved = collect.write_job_usage(usage_job, status, capture, measurements)
    if saved.job != usage_job or saved.outcome is not status:
        raise ValueError("The saved usage receipt belongs to a different job or outcome.")


NO_DOCUMENT_JOB_STOP = staff.NoDocumentJob()


def recover_document_job(folder: Path, *, missing_caller: staff.StaffSnapshot | None = None,
                         stopping: staff.ActiveDocumentJob | staff.NoDocumentJob = NO_DOCUMENT_JOB_STOP,
                         unstarted_reply: staff.DocumentJobReply | staff.NoDocumentJob = NO_DOCUMENT_JOB_STOP,
                         ) -> astra_work.DocumentJob:
    """Finish cleanup and retry a saved notice on the launch host. An unstarted reply ends a job that has no client."""
    from scripts.production import worker

    with file_lock.exclusive(folder / "document-job.lock"):
        job = astra_work.read_document_job(folder)
        if isinstance(job.launch, astra_work.JobBriefSubmitting):
            job = _recover_document_brief(folder, job, job.launch)
        launch = job.launch
        if (isinstance(unstarted_reply, staff.DocumentJobReply) and isinstance(launch, astra_work.JobLaunchNotStarted)
                and isinstance(job.outcome, astra_work.JobStillRunning)):
            proof = staff.DocumentJobHostProof(remote.local_machine(), job.brief.digest)
            # The staff authority accepts a reply that it already holds.
            if not staff.publish_document_job_reply(staff.StaffId(job.brief.caller), proof, job.id, unstarted_reply):
                return job
            # The command shows the reply to its caller, so the job sends no notice.
            job = replace(job, outcome=astra_work.DocumentJobOutcome(
                unstarted_reply.status, unstarted_reply.text, f"document-job:{job.id}", accepted=True, cleaned=True))
            astra_work.write_document_job(folder, job)
            return job
        if (missing_caller is not None and isinstance(job.outcome, astra_work.JobStillRunning)
                and isinstance(launch, astra_work.JobLaunchLocation)
                and staff.same_worktree_host(launch.host, remote.local_machine())):
            job = replace(job, outcome=astra_work.DocumentJobOutcome(
                "interrupted", "The document job caller no longer exists.", f"document-job:{job.id}"))
            astra_work.write_document_job(folder, job)
        if (isinstance(launch, astra_work.JobLaunchUnproved)
                and staff.same_worktree_host(launch.host, remote.local_machine())):
            interruption = job.outcome
            if isinstance(interruption, astra_work.JobStillRunning) or not interruption.cleaned:
                client = herdr.Herdr(launch.herdr_session)
                panes = [row for row in client.panes() if row.get("label") == job.name]
                if panes:
                    if len(panes) != 1 or (missing_caller is None and not _idle_limit_reached(launch)):
                        return job
                    pane = panes[0]
                    if not (terminal := pane.get("terminal_id")) or not client.close_terminal_pane(pane["pane_id"], terminal):
                        return job
                if isinstance(interruption, astra_work.JobStillRunning):
                    interruption = astra_work.DocumentJobOutcome(
                        "interrupted", ("The document job reached its idle limit." if panes else
                                        "The document job pane closed during startup."), f"document-job:{job.id}")
                    job = replace(job, outcome=interruption)
                    astra_work.write_document_job(folder, job)
                caller = staff.StaffId(job.brief.caller)
                bound = _bound_worker(missing_caller or staff.snapshot(), job)
                source = bound.current_session if bound is not None else staff.DocumentJobHostProof(launch.host, job.brief.digest)
                if bound is not None or missing_caller is None:
                    if not staff.publish_document_job_reply(caller, source, job.id,
                                                           staff.DocumentJobReply(interruption.status, interruption.reply)):
                        return job
                _capture_document_job_usage(folder, job, launch, interruption)
                if bound is not None and not staff.retire_document_job(bound.current_session, job.id):
                    return job
                interruption = replace(interruption, cleaned=True)
                job = replace(job, outcome=interruption)
                astra_work.write_document_job(folder, job)
            return _finish_document_job_notice(folder, job, interruption, missing_caller is None)
        if (not isinstance(launch, astra_work.DocumentJobClient)
                or not staff.same_worktree_host(launch.host, remote.local_machine())):
            return job
        if isinstance(stopping, staff.ActiveDocumentJob) and (
                stopping.binding.job_id != job.id or stopping.owner.native_session != launch.native_id):
            raise ValueError("The document job client changed before the stop.")
        outcome = job.outcome
        if isinstance(outcome, astra_work.JobStillRunning):
            client = herdr.Herdr(launch.herdr_session)
            row = client.pane_row(launch.pane)
            source = _document_transcript(job, launch)
            receipt = _document_reply_receipt(folder, job, source) if source is not None else worker.DispatchNotSubmitted()
            expired = (isinstance(stopping, staff.NoDocumentJob) and not isinstance(receipt, worker.DispatchComplete)
                       and _idle_limit_reached(launch, source))
            same_terminal = not isinstance(row, pane_reader.NoPane) and row.get("terminal_id") == launch.terminal
            if (not isinstance(receipt, worker.DispatchComplete) and same_terminal and not expired
                    and isinstance(stopping, staff.NoDocumentJob)
                    and not isinstance(client.pane_activity(launch.pane), herdr.PaneAtShell)):
                if isinstance(launch, astra_work.JobLaunchProved):
                    _try_nudge(folder, job, launch, client,
                               reply_seen=isinstance(receipt, worker.DispatchSubmitted) and bool(receipt.reply.strip()))
                return job
            if isinstance(receipt, worker.DispatchComplete):
                outcome = astra_work.DocumentJobOutcome("completed", receipt.reply, f"document-job:{job.id}")
            else:
                partial = receipt.reply if isinstance(receipt, worker.DispatchSubmitted) else ""
                fallback = folder / "partial-reply.md"
                if not partial and fallback.is_file():
                    partial = fallback.read_text(encoding="utf-8")
                reason = ("The document job reached its idle limit." if expired else
                          "The document job stopped before it returned a reply.")
                reply = f"{reason}\n\n{partial}" if partial else reason
                outcome = astra_work.DocumentJobOutcome("interrupted", reply, f"document-job:{job.id}")
            job = replace(job, outcome=outcome)
            astra_work.write_document_job(folder, job)
        if not outcome.cleaned:
            _ = _saved_transcript(folder, job, launch, preserve=True)
            client = herdr.Herdr(launch.herdr_session)
            row = client.pane_row(launch.pane)
            if not isinstance(row, pane_reader.NoPane) and row.get("terminal_id") == launch.terminal:
                if not client.close_terminal_pane(launch.pane, launch.terminal):
                    return job
            if _client_still_running(launch):
                return job
            _ = _saved_transcript(folder, job, launch, preserve=True)
            if missing_caller is None or _bound_worker(missing_caller, job) is not None:
                # The job of a caller with a session address has no worker row to prove its reply.
                source = (staff.DocumentJobHostProof(launch.host, job.brief.digest)
                          if isinstance(job.brief.caller_address, SessionAddress) else staff.native_id(launch.native_id))
                if not staff.publish_document_job_reply(staff.StaffId(job.brief.caller),
                        source, job.id, staff.DocumentJobReply(outcome.status, outcome.reply)):
                    return job
            _capture_document_job_usage(folder, job, launch, outcome)
            records = pane_launch.record_directory() / f"{launch.herdr_session}.json"
            entry = pane_launch.read_strict(records).get(launch.pane)
            if entry is not None:
                if entry.get("session_id") != launch.native_id or entry.get("config_dir") != launch.account_home:
                    return job
                pane_launch.retire_launch(records, launch.pane, entry)
            native = staff.native_id(launch.native_id)
            if not staff.retire_document_job(native, job.id):
                return job
            outcome = replace(outcome, cleaned=True)
            job = replace(job, outcome=outcome)
            astra_work.write_document_job(folder, job)
        return _finish_document_job_notice(folder, job, outcome, missing_caller is None)


def _finish_document_job_notice(folder: Path, job: astra_work.DocumentJob,
                                outcome: astra_work.DocumentJobOutcome, notify: bool) -> astra_work.DocumentJob:
    if notify and not outcome.accepted and _caller_session_ended(job.brief):
        # No session can read the notice. The saved result stays.
        notify = False
    if notify and not outcome.accepted and _deliver_document_job_notice(folder, job, outcome):
        outcome = replace(outcome, accepted=True)
        job = replace(job, outcome=outcome)
        astra_work.write_document_job(folder, job)
    if outcome.accepted or not notify:
        _job_pending_path(job.id).unlink(missing_ok=True)
    return job


def _caller_session_ended(brief: astra_work.DocumentBrief) -> bool:
    """Tell if the live session check proves the end of a caller with a session address and no staff row."""
    address = brief.caller_address
    if (not isinstance(address, SessionAddress)
            or not isinstance(herdr.read_conversation(address.native_id, address.family), herdr.StoppedConversation)):
        return False
    # A member that is stopped for a move or a restart can come back with this native ID.
    record = staff.snapshot()
    return record.completeness == staff.StaffCompleteness.COMPLETE and record.by_current_session(address.native_id) is None


def _deliver_document_job_notice(folder: Path, job: astra_work.DocumentJob,
                                 outcome: astra_work.DocumentJobOutcome) -> bool:
    caller = staff.StaffId(job.brief.caller)
    address = job.brief.caller_address
    recorded = False
    if isinstance(address, SessionAddress):
        recipient = ["--to", str(address)]
    else:
        if staff.delivery_recorded(caller, outcome.notice_id):
            return True
        target = staff.resolve_owner(staff.snapshot(), caller)
        if not isinstance(target, (staff.StaffOwner, staff.LegacyOwner)) or not document_job_caller_kind(target.row.kind):
            return False
        recorded = isinstance(target, staff.StaffOwner)
        recipient = ["--to", caller, "--recipient-kind", target.row.kind]
    script = Path(__file__).resolve().parents[1]
    host = job.launch.host if isinstance(job.launch, astra_work.DocumentJobClient) else remote.local_machine()
    text = f"Document job {outcome.status}. Run `{job_command(job.brief)}` to read the reply. The brief is at {host}:{folder}."
    options = ["--delivery-id", outcome.notice_id] if recorded else []
    command = session_send.send_argv(
        *recipient, "--from", job.name, "--text", text,
        "--key", outcome.notice_id, "--once-per-key", *options, urgent=False,
        python_interpreter=script / "lib/py")
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    if recorded:
        return staff.delivery_recorded(caller, outcome.notice_id)
    return done.returncode == 0 and done.stdout.startswith(("SENT:", "SKIPPED:"))


def retry_document_jobs() -> None:
    """Recover pending jobs from the launcher's records."""
    root = astra_work.document_jobs_root()
    pending_jobs = list((root / "pending").iterdir()) if (root / "pending").is_dir() else []
    # One staff read serves every job; a run with only stale pointers needs none.
    record: staff.StaffSnapshot | None = None
    for pending in pending_jobs:
        try:
            folder = Path(pending.read_text(encoding="utf-8").strip())
        except FileNotFoundError:
            continue
        try:
            if not folder.is_absolute() or folder.resolve() != folder or not folder.is_dir():
                pending.unlink(missing_ok=True)
                continue
            with file_lock.exclusive(folder / "document-job.lock"):
                try:
                    job = astra_work.read_document_job(folder)
                except FileNotFoundError:
                    pending.unlink(missing_ok=True)
                    continue
                if job.id != pending.name or isinstance(job.launch, astra_work.JobLaunchNotStarted):
                    pending.unlink(missing_ok=True)
                    continue
            if isinstance(job.brief.caller_address, SessionAddress):
                _ = recover_document_job(folder)
                continue
            if record is None:
                record = staff.snapshot()
            caller = record.by_id(staff.StaffId(job.brief.caller))
            if caller is None and record.completeness == staff.StaffCompleteness.COMPLETE:
                _ = recover_document_job(folder, missing_caller=record)
                continue
            if (caller is not None and isinstance(job.launch, astra_work.JobLaunchUnproved)
                    and isinstance(job.outcome, astra_work.JobStillRunning) and _bound_worker(record, job) is not None):
                job = start_document_job(folder, caller)
                if isinstance(job.launch, astra_work.DocumentJobClient) or (isinstance(job.launch, astra_work.JobLaunchUnproved) and job.launch.not_sent):
                    continue
            _ = recover_document_job(folder)
        except (OSError, ValueError, KeyError, staff.StaffRefused, herdr_types.HerdrFailure) as error:
            print(f"document job {pending.name}: {error}", file=sys.stderr)
