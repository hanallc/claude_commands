"""Give a live conversation a producer role without changing its native identity."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

from scripts.accounts import accounts
from scripts.agents import producer_creation, producer_lifecycle, stop_resume, worker_lifecycle
from scripts.claude_to_codex.sync import command_for_family
from scripts.herdr import herdr, pane_launch, pane_reader
from scripts.lib import models_registry, registry_rows
from scripts.lib.transcripts import transcript_paths
from scripts.production import staff
from scripts.production.development_roles import base_kind
from scripts.whoami import agent_accounts


@dataclass(frozen=True)
class Target:
    pane: str
    tab: str
    identity: str
    settings: models_registry.LaunchSettings
    home: Path
    account: str

    def account_report(self, destination: str) -> str:
        if destination == self.account:
            return self.account
        role = "workers" if self.settings.kind == "codex" else "producer"
        return f"{self.account} -> {destination} ({role} account); same conversation {self.identity}"

    def model_row(self, name: str) -> registry_rows.RowChange:
        key = "producer." + registry_rows.encode_component(name)
        settings = self.settings
        return registry_rows.RowChange("roles", key, f"{key}={settings.kind}:{settings.model}:{settings.effort}")


def save_profile(row: registry_rows.RowChange) -> models_registry.LaunchModelConfiguration:
    current = models_registry.current_launch_snapshot()
    if registry_rows.values(current.text).get((row.section, row.key)) == row.replacement.partition("=")[2]:
        return current
    after = registry_rows.replay(current.text, [row], False)
    candidate = models_registry.LaunchModelConfiguration(
        current.path, after, registry_rows.configuration_rows(after), current.cli, current.frozen_catalog)
    _ = models_registry.producer_launch_settings(name=registry_rows.decode_component(row.key.partition(".")[2]),
                                                  configuration=candidate)
    result = models_registry.save_registry(current.path, current.text, after, f"Set the profile for {row.key}")
    if result.publication == models_registry.RegistryPublication.DEFERRED:
        print(f"The {row.key} row is live now. The running merge publishes it to main.")
    elif result.publication == models_registry.RegistryPublication.UNCONFIRMED:
        raise OSError(f"The {row.key} row is live. Publication failed. {result.detail}")
    return models_registry.current_launch_snapshot()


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


def _claude_registry_key(version: str, home: Path) -> str:
    from scripts.agents import restart

    keys = [row.key for row in models_registry.current_launch_snapshot().rows if row.section == "claude.agents" and row.key]
    for key in keys:
        try:
            resolved = restart.claude_account_version(key, home)
        except ValueError:
            continue
        if resolved == version:
            return key
    raise ValueError(f"The producer row accepts only {', '.join(keys)}. No key selects {version}. "
                     + "Use /model to change the session model first.")


def observe(client: herdr.Herdr, pane: str, identity: str, tab: str) -> Target:
    entry = stop_resume.producer_adoption_launch(identity, pane, client)
    settings, home = stop_resume.producer_conversation_profile(client, entry)
    if settings.kind == "claude":
        settings = settings._replace(model=_claude_registry_key(settings.model, home))
    account = accounts.claude_config_label(home) if settings.kind == "claude" else agent_accounts.codex_home_role_label(home)
    return Target(pane, tab, identity, settings, home, account)


def _recover(saved: dict[str, object]) -> Target:
    def field(key: str) -> str:
        return pane_reader.json_text(saved.get(key), key)

    kind = field("kind")
    if kind != "claude" and kind != "codex":
        raise ValueError("Unknown producer family in the saved cast")
    settings = models_registry.LaunchSettings(kind, field("model"), field("effort"), "")
    return Target(field("pane"), field("tab"), field("identity"), settings, Path(field("home")), field("account"))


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
            identity, pane, tab = target.identity, target.pane, target.tab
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
        if target.settings.kind == "claude":
            destination = accounts.role_account("producer")
            label = destination.label
            if (destination.dir.resolve() != target.home.resolve()
                    and not transcript_paths(destination.dir / "projects", f"*/{identity}.jsonl")):
                raise ValueError(f"{destination.label} has no Claude transcript for {identity}. "
                                 + f"Run agents move {identity} {destination.label}.")
        elif dry_run:
            label = accounts.role_account("workers").label
        else:
            label = target.account
        print(f"Session {identity}, tab {tab}, pane {pane}, home {target.home}")
        print(f"Producer {name}, README {folder / 'README.md'}, job {job}")
        change = target.model_row(name)
        print(change.replacement)
        if dry_run:
            print(target.account_report(label))
            return 0

        def prepare_cast() -> models_registry.LaunchModelConfiguration:
            configuration = save_profile(change)
            producer_lifecycle.prepare_folder(folder, producer_lifecycle.producer_readme(name, job))
            return configuration

        if own is None or not recovering:
            _ = stop_resume.adopt_named_producer(stop_resume.ProducerFirstStart(name, folder), identity, pane, client,
                settings=target.settings, configured_home=target.home, configuration=prepare_cast)
            own = staff.initial_snapshot().by_current_session(identity)
        else:
            _ = save_profile(change)
        if own is None:
            raise ValueError(f"{identity}: producer admission did not record the conversation")
        producer_creation.write_record(journal, {"session": session, "identity": identity, "pane": pane, "tab": tab,
            "account": target.account, "home": str(target.home), "kind": target.settings.kind,
            "model": target.settings.model, "effort": target.settings.effort})
        with staff.row_operation(own.id):
            if staff.initial_snapshot().by_current_session(identity) is None:
                raise ValueError(f"{name}: the producer changed. Run agents status.")
            stopped = stop_resume.stop_producer(own.id, f"cast as producer {name}", deadline=worker_lifecycle.effective_deadline())
            if not isinstance(stopped, (stop_resume.Stopped, stop_resume.NotRunning)):
                raise ValueError(stopped.reason if isinstance(stopped, stop_resume.StopFailed) else f"{name}: stop failed")
            command = command_for_family("/producer:produce", target.settings.kind)
            message = stop_resume.ProducerCastMessage(
                f"You are now producer {name}. Run {command} and continue your last unfinished work.")
            resumed = stop_resume.resume(str(own.id), why=message, client=client)
        if not isinstance(resumed, stop_resume.ClaudeUp):
            raise ValueError(resumed.reason if isinstance(resumed, stop_resume.ResumeFailed) else f"{name}: resume failed")
        if resumed.session_id != identity:
            raise ValueError(f"{name}: expected conversation {identity}, resumed {resumed.session_id}. Run agents status.")
        print(f"Producer {name}, staff {own.id}, tab {name}, pane {resumed.pane_id}")
        print(target.account_report(resumed.account))
        print(f"Conversation before {identity}, after {resumed.session_id}")
        journal.unlink()
        producer_lifecycle.tell_list_producer(own, job)
        return 0
