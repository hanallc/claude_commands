"""Give a live conversation a producer role without changing its native identity."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from scripts.accounts import accounts
from scripts.agents import producer_creation, producer_lifecycle, restart, stop_resume, worker_lifecycle
from scripts.herdr import herdr, pane_launch, pane_reader
from scripts.lib import models_registry
from scripts.production import staff
from scripts.production.development_roles import base_kind
from scripts.whoami import agent_accounts


@dataclass(frozen=True)
class Target:
    pane: str
    tab: str
    profile: stop_resume.ProducerCast

    def model_row(self, name: str) -> str:
        settings = self.profile.settings
        return f"producer.{name}={settings.kind}:{settings.model}:{settings.effort}"


def resolve(client: herdr.Herdr, session: str, by_id: bool) -> tuple[str, str, str]:
    panes = client.panes()
    titles = {tab["tab_id"]: tab.get("label") for tab in client.listed("tab")}
    matches: list[tuple[str, str, str]] = []
    for pane in panes:
        title = titles.get(pane.get("tab_id", "")) or pane.get("label") or pane["pane_id"]
        if by_id:
            if pane["session_id"] and pane["session_id"] != session:
                continue
        elif title != session:
            continue
        for identity in pane_launch.native_sessions(client, pane):
            if not by_id or identity == session:
                matches.append((pane["pane_id"], identity, str(title)))
    if not matches:
        raise ValueError(f"{session}: no live conversation. Run agents status.")
    if len(matches) > 1:
        choices = "\n".join(f"pane {pane}, session {identity}: agents cast {identity} producer NAME"
                            for pane, identity, _ in matches)
        raise ValueError(f"{session}: several tabs match. Choose one session and give NAME.\n{choices}")
    return matches[0]


def observe(client: herdr.Herdr, pane: str, identity: str, tab: str) -> Target:
    entry = stop_resume.producer_adoption_launch(identity, pane, client)
    kind = pane_launch.saved_kind(entry)
    process = client.foreground_launch(pane, kind)
    if process.process.current_identity != identity:
        raise ValueError(f"{pane}: the conversation changed. Run agents status.")
    variable = "CODEX_HOME" if kind == "codex" else "CLAUDE_CONFIG_DIR"
    home = restart.process_account_home(process.process.environment, variable, kind)
    if kind == "claude":
        shown = restart.claude_pane_profile(client, pane, client.command_terminal(pane), identity)
        model = "claude-" + shown.model if shown.model else ""
        effort = shown.effort
        account = accounts.claude_config_label(home)
    else:
        started = accounts.session_started_at(process.pid, process.process.started)
        if not isinstance(started, datetime):
            raise ValueError(f"{pane}: cannot read the Codex start time")
        current = accounts.WorkerModelRecorder().codex_transcript_model(home, identity, started, live=True)
        if not isinstance(current, accounts.ObservedSessionModel):
            raise ValueError(f"{pane}: cannot read the Codex model and effort")
        model, effort = current.model, current.effort
        account = agent_accounts.codex_home_role_label(home)
    if not model:
        raise ValueError(f"{pane}: cannot read the Claude model")
    settings = models_registry.LaunchSettings(kind, model, effort, "")
    return Target(pane, tab, stop_resume.ProducerCast(identity, settings, home, account))


def _recover(saved: dict[str, object]) -> Target:
    def field(key: str) -> str:
        return pane_reader.json_text(saved.get(key), key)

    kind = field("kind")
    if kind not in ("claude", "codex"):
        raise ValueError("Unknown producer family in the saved cast")
    settings = models_registry.LaunchSettings(kind, field("model"), field("effort"), "")
    return Target(field("pane"), field("tab"), stop_resume.ProducerCast(field("identity"), settings, Path(field("home")), field("account")))


def run(session: str, name: str, *, job: str, dry_run: bool) -> int:
    try:
        _ = staff.native_id(session)
    except staff.StaffRefused:
        by_id = False
    else:
        by_id = True
        if not name:
            raise ValueError(f"{session}: give NAME. Run agents cast {session} producer NAME.")
    name = name or session
    producer_lifecycle.check_request(name, job)
    client = herdr.Herdr(herdr.shared_session())
    folder = stop_resume.producer_folder(name)
    journal = producer_creation.cast_path(name)
    with nullcontext() if dry_run else producer_creation.operation(name):
        record = staff.initial_snapshot()
        saved = producer_creation.read_record(journal)
        target = _recover(saved) if saved and saved.get("session") == session else None
        if target is not None:
            identity, pane, tab = target.profile.identity, target.pane, target.tab
        else:
            pane, identity, tab = resolve(client, session, by_id)
        own = record.by_current_session(identity)
        if own is not None and (base_kind(own.kind) != "producer" or own.name != name):
            raise ValueError(f"{identity}: already {own.kind} {own.name}. Run agents status.")
        try:
            producer_lifecycle.require_free_name(name, record, own=own, pane=pane)
        except ValueError as error:
            raise ValueError(f"{error}. Run agents cast {identity} producer NEW_NAME.") from error
        recovering = target is not None
        if target is None:
            target = observe(client, pane, identity, tab)
        profile = target.profile
        print(f"Session {identity}, tab {tab}, pane {pane}, account {profile.account} ({profile.home})")
        print(f"Producer {name}, README {folder / 'README.md'}, job {job}")
        print(target.model_row(name))
        if dry_run:
            return 0

        # Publish the observed model row here when the named producer writer is available.
        configuration = models_registry.launch_snapshot()
        if own is None or not recovering:
            producer_lifecycle.prepare_folder(folder, producer_lifecycle.producer_readme(name, job))
            _ = stop_resume.adopt_named_producer(stop_resume.ProducerFirstStart(name, folder), identity, pane, client,
                settings=profile.settings, configured_home=profile.home, configuration=configuration)
            own = staff.initial_snapshot().by_current_session(identity)
        if own is None:
            raise ValueError(f"{identity}: producer admission did not record the conversation")
        producer_creation.write_record(journal, {"session": session, "identity": identity, "pane": pane, "tab": tab,
            "account": profile.account, "home": str(profile.home), "kind": profile.settings.kind,
            "model": profile.settings.model, "effort": profile.settings.effort})
        with staff.row_operation(own.id):
            if staff.initial_snapshot().by_current_session(identity) is None:
                raise ValueError(f"{name}: the producer changed. Run agents status.")
            stopped = stop_resume.stop_producer(own.id, f"cast as producer {name}", deadline=worker_lifecycle.effective_deadline())
            if not isinstance(stopped, (stop_resume.Stopped, stop_resume.NotRunning)):
                raise ValueError(stopped.reason if isinstance(stopped, stop_resume.StopFailed) else f"{name}: stop failed")
            resumed = stop_resume.resume_cast(own, profile, client)
        if not isinstance(resumed, stop_resume.ClaudeUp):
            raise ValueError(resumed.reason if isinstance(resumed, stop_resume.ResumeFailed) else f"{name}: resume failed")
        if resumed.session_id != identity:
            raise ValueError(f"{name}: expected conversation {identity}, resumed {resumed.session_id}. Run agents status.")
        print(f"Producer {name}, staff {own.id}, account {resumed.account}, tab {name}, pane {resumed.pane_id}")
        print(f"Conversation before {identity}, after {resumed.session_id}")
        journal.unlink()
        producer_lifecycle.tell_list_producer(own, job)
        return 0
