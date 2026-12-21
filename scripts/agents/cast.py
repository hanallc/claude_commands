"""Give a live conversation a producer role without changing its native identity."""
from __future__ import annotations

import shlex
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Literal

from scripts.accounts import accounts
from scripts.agents import producer_creation, producer_lifecycle, stop_resume, worker_lifecycle
from scripts.claude_to_codex.sync import command_for_family
from scripts.herdr import herdr, herdr_types, pane_launch, pane_reader
from scripts.lib import models_registry, registry_rows
from scripts.lib.transcripts import transcript_paths
from scripts.production import staff
from scripts.production.development_roles import base_kind, is_test_kind
from scripts.whoami import agent_accounts


class CastStage(Enum):
    STARTED = "started"
    ADMITTED = "admitted"
    RESUMED = "resumed"


@dataclass(frozen=True)
class StaffCast:
    stage: Literal[CastStage.ADMITTED, CastStage.RESUMED]
    staff_id: staff.StaffId
    producer_pane: str = ""


@dataclass(frozen=True)
class Target:
    pane: str
    tab: str
    identity: str
    settings: models_registry.LaunchSettings
    home: Path
    account: str
    terminal: str = ""

    def account_report(self, destination: str) -> str:
        if destination == self.account:
            return self.account
        role = "workers" if self.settings.kind == "codex" else "producer"
        return f"{self.account} -> {destination} ({role} account); same conversation {self.identity}"

    def model_row(self, name: str) -> registry_rows.RowChange:
        key = "producer." + registry_rows.encode_component(name)
        settings = self.settings
        return registry_rows.RowChange("roles", key, f"{key}={settings.kind}:{settings.model}:{settings.effort}")

    def record(self, journal: Path, session: str, job: str, progress: Literal[CastStage.STARTED] | StaffCast) -> None:
        fields = ({"stage": progress.stage.value, "staff": progress.staff_id, "producer_pane": progress.producer_pane}
                  if isinstance(progress, StaffCast) else {"stage": CastStage.STARTED.value})
        producer_creation.write_record(journal, {**fields, "session": session, "job": job,
            "identity": self.identity, "pane": self.pane, "terminal": self.terminal, "tab": self.tab, "account": self.account,
            "home": str(self.home), "kind": self.settings.kind, "model": self.settings.model, "effort": self.settings.effort})


def save_profile(edit: models_registry.ConditionalProfileRows) -> models_registry.LaunchModelConfiguration:
    row, = edit.changes
    if registry_rows.values(edit.snapshot.text).get((row.section, row.key)) == row.replacement.partition("=")[2]:
        return models_registry.LaunchModelConfiguration(*edit.snapshot)
    result = models_registry.apply_cast_profile(edit)
    if result.publication == models_registry.RegistryPublication.DEFERRED:
        print(f"The {row.key} row is live now. The running merge publishes it to main.")
    elif result.publication == models_registry.RegistryPublication.UNCONFIRMED:
        raise OSError(f"The {row.key} row is live. Publication failed. {result.detail}")
    return models_registry.current_launch_snapshot()


class NoLiveConversation(ValueError):
    """The selector has no live match."""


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
        raise NoLiveConversation(f"{session}: no live conversation. Run agents status.")
    if len(matches) > 1:
        choices = "\n".join(f"pane {pane}, session {identity}: agents cast {identity} producer NAME"
                            for pane, identity, _ in matches)
        raise ValueError(f"{session}: several tabs match. Choose one session and give NAME.\n{choices}")
    return matches[0]


def _claude_registry_key(version: str, home: Path, destination: accounts.ClaudeLaunchAccount) -> str:
    from scripts.agents import restart

    keys = [row.key for row in models_registry.current_launch_snapshot().rows if row.section == "claude.agents" and row.key]
    same_home = home.resolve() == destination.dir.resolve()
    account = accounts.claude_config_label(home)
    for key in keys:
        try:
            if restart.claude_account_version(key, home) != version:
                continue
            account = destination.label
            if same_home or restart.claude_account_version(key, destination.dir) == version:
                return key
        except ValueError:
            continue
    raise ValueError(f"The producer row accepts only {', '.join(keys)}. No matching key selects {version} on {account}. "
                     + "Use /model to change the session model first.")


def observe(client: herdr.Herdr, pane: str, identity: str, tab: str) -> Target:
    entry = stop_resume.producer_adoption_launch(identity, pane, client)
    settings, home = stop_resume.producer_conversation_profile(client, entry)
    if settings.kind == "claude":
        settings = settings._replace(model=_claude_registry_key(settings.model, home, accounts.role_account("producer")))
    account = accounts.claude_config_label(home) if settings.kind == "claude" else agent_accounts.codex_home_role_label(home)
    return Target(pane, tab, identity, settings, home, account, client.command_terminal(pane))


def _recover(saved: dict[str, object]) -> Target:
    def field(key: str) -> str:
        return pane_reader.json_text(saved.get(key), key)

    kind = field("kind")
    if kind != "claude" and kind != "codex":
        raise ValueError("Unknown producer family in the saved cast")
    settings = models_registry.LaunchSettings(kind, field("model"), field("effort"), "")
    return Target(field("pane"), field("tab"), field("identity"), settings, Path(field("home")), field("account"),
                  field("terminal") if saved.get("terminal") else "")


@dataclass(frozen=True)
class CastSelection:
    pane: str
    identity: str
    tab: str
    job: str
    stage: CastStage
    journal_record: dict[str, object]


def _owns_cast(record: staff.StaffSnapshot, name: str, saved: dict[str, object]) -> bool:
    identity = pane_reader.json_text(saved.get("identity"), "cast identity")
    row = record.by_current_session(identity)
    return (row is not None and row.name == name and base_kind(row.kind) == "producer"
            and (saved.get("stage") == CastStage.STARTED.value or saved.get("staff") == row.id))


def _select_cast(client: herdr.Herdr, session: str, by_id: bool, name: str, job: str,
                 record: staff.StaffSnapshot, journal: Path) -> CastSelection:
    try:
        live = resolve(client, session, by_id)
    except NoLiveConversation as error:
        live = error
    try:
        saved = producer_creation.read_record(journal)
        if not saved:
            if isinstance(live, NoLiveConversation):
                raise live
            return CastSelection(*live, job, CastStage.STARTED, {})
        stage = CastStage(saved.get("stage"))
        previous = pane_reader.json_text(saved.get("identity"), "cast identity")
    except NoLiveConversation:
        raise
    except (ValueError, herdr_types.HerdrFailure) as error:
        raise ValueError(f"{journal}: invalid cast record.\nrm {shlex.quote(str(journal))}\nThen repeat the command.") from error

    admitted = _owns_cast(record, name, saved)
    if isinstance(live, NoLiveConversation):
        if (stage is CastStage.STARTED or not admitted
                or session not in (previous, saved.get("session"), saved.get("tab"), name)):
            raise live
        live = (pane_reader.json_text(saved.get("pane"), "cast pane"), previous,
                pane_reader.json_text(saved.get("tab"), "cast tab"))
    if live[1] != previous or (stage is not CastStage.STARTED and not admitted):
        return CastSelection(*live, job, CastStage.STARTED, {})
    return CastSelection(*live, pane_reader.json_text(saved.get("job", job), "cast job"), stage, saved)


@contextmanager
def _report_interruption(journal: Path, name: str, folder: Path) -> Generator[None]:
    try:
        yield
    except (ValueError, OSError, RuntimeError, staff.StaffRefused, staff.StaffNotFound, herdr_types.HerdrFailure) as error:
        if not journal.is_file():
            raise
        remaining = ["cast journal"]
        advice = ""
        try:
            saved = producer_creation.read_record(journal)
            admitted = _owns_cast(staff.initial_snapshot(), name, saved)
            if admitted:
                remaining.append("staff row")
            if admitted or saved.get("stage") == CastStage.STARTED.value:
                advice = " Repeat the same command to complete the cast."
            if admitted:
                advice += f" To remove the staff row and journal, run agents retire {shlex.quote(name)}."
        except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure):
            remaining.append("staff ownership unconfirmed")
        try:
            key = "producer." + registry_rows.encode_component(name)
            if ("roles", key) in registry_rows.values(models_registry.current_launch_snapshot().text):
                remaining.append("model row")
            if (folder / "README.md").is_file():
                remaining.append("README")
        except (OSError, ValueError, staff.StaffRefused):
            remaining.append("other records unconfirmed")
        raise ValueError(f"{error} Remaining records include {', '.join(remaining)}.{advice}") from error


def _close_source(client: herdr.Herdr, target: Target, producer_pane: str) -> None:
    if not target.terminal or not producer_pane or target.pane == producer_pane:
        return
    try:
        if not client.close_tab_confirmed(target.pane, terminal=target.terminal):
            print(f"Kept the source pane {target.pane}. Herdr did not confirm that the tab closed.")
    except (herdr_types.HerdrFailure, OSError, ValueError) as error:
        print(f"Kept the source pane {target.pane}. {error}")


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
        choice = _select_cast(client, session, by_id, name, job, record, journal)
        pane, identity, tab = choice.pane, choice.identity, choice.tab
        stage, job = choice.stage, choice.job
        own = record.by_current_session(identity)
        if own is not None and (base_kind(own.kind) != "producer" or own.name != name):
            raise ValueError(f"{identity}: already {own.kind} {own.name}. Run agents status.")
        if own is not None and not choice.journal_record:
            if not dry_run:
                journal.unlink(missing_ok=True)
            print(f"{identity} is already producer {name}.")
            return 0
        if stage is CastStage.RESUMED:
            if own is None:
                raise ValueError(f"{identity}: the producer changed. Run agents status.")
            if not dry_run:
                with _report_interruption(journal, name, folder):
                    destination = choice.journal_record.get("producer_pane")
                    if isinstance(destination, str) and destination:
                        _close_source(client, _recover(choice.journal_record), destination)
                    producer_lifecycle.tell_list_producer(own, job)
                    journal.unlink()
            return 0
        try:
            producer_lifecycle.require_free_name(name, record, own=own, pane=pane)
        except ValueError as error:
            raise ValueError(f"{error}. Run agents cast {identity} producer NEW_NAME.") from error
        if stage is CastStage.STARTED:
            target = observe(client, pane, identity, tab)
        else:
            target = _recover(choice.journal_record)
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
        edit = models_registry.prepare_cast_profile(models_registry.current_launch_snapshot(), change)
        print(change.replacement)
        if dry_run:
            print(target.account_report(label))
            return 0

        if stage is CastStage.STARTED:
            _ = stop_resume.prove_producer_adoption(identity, pane, client, target.settings, target.home)
            target.record(journal, session, job, CastStage.STARTED)
        with _report_interruption(journal, name, folder):
            if stage is CastStage.STARTED:
                configuration = save_profile(edit)
                producer_lifecycle.prepare_folder(folder, producer_lifecycle.producer_readme(name, job))
                _ = stop_resume.adopt_named_producer(stop_resume.ProducerFirstStart(name, folder), identity, pane, client,
                    settings=target.settings, configured_home=target.home, configuration=configuration, source_owner=own,
                    profile_check=pane_launch.ProducerProfileCheck.LIVE_ADOPTION)
                own = staff.initial_snapshot().by_current_session(identity)
            else:
                _ = save_profile(edit)
            if own is None:
                raise ValueError(f"{identity}: producer admission did not record the conversation")
            target.record(journal, session, job, StaffCast(CastStage.ADMITTED, own.id))
            with staff.row_operation(own.id):
                if staff.initial_snapshot().by_current_session(identity) is None:
                    raise ValueError(f"{name}: the producer changed. Run agents status.")
                stopped = stop_resume.stop_producer(own.id, f"cast as producer {name}", deadline=worker_lifecycle.effective_deadline())
                if not isinstance(stopped, (stop_resume.Stopped, stop_resume.NotRunning)):
                    raise ValueError(stopped.reason if isinstance(stopped, stop_resume.StopFailed) else f"{name}: stop failed")
                if is_test_kind(own.kind):
                    message = stop_resume.ProducerCastMessage(
                        f"You are now test producer {name}. You have no assignments. Contact no session. "
                        + "Reply only to a message that you receive.")
                else:
                    command = command_for_family("/producer:produce", target.settings.kind)
                    message = stop_resume.ProducerCastMessage(
                        f"You are now producer {name}. Run {command} and continue your last unfinished work.")
                resumed = stop_resume.resume(str(own.id), why=message, client=client)
            if not isinstance(resumed, stop_resume.ClaudeUp):
                raise ValueError(resumed.reason if isinstance(resumed, stop_resume.ResumeFailed) else f"{name}: resume failed")
            if resumed.session_id != identity:
                raise ValueError(f"{name}: expected conversation {identity}, resumed {resumed.session_id}. Run agents status.")
            target.record(journal, session, job, StaffCast(CastStage.RESUMED, own.id, resumed.pane_id))
            _close_source(client, target, resumed.pane_id)
            print(f"Producer {name}, staff {own.id}, tab {name}, pane {resumed.pane_id}")
            print(target.account_report(resumed.account))
            print(f"Conversation before {identity}, after {resumed.session_id}")
            producer_lifecycle.tell_list_producer(own, job)
            journal.unlink()
            return 0
