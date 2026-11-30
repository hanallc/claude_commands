#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Add a Claude or Codex account on natedev and the Mac in one terminal run.

`new-account claude8` or `new-account codex3 <login>`, in a terminal on natedev.
The wizard drives the Mac over ssh. Each step reads its state from the machines,
so a rerun continues at the first open step. It never shows a token or secret;
each change to settings.json or nixos asks first. ~/.claude/docs/accounts.md is the guide.

`new_account.py local <folders|login|files> <label>` prints one machine's state as
JSON; the wizard runs it on the Mac over ssh.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast

from scripts.accounts import accounts  # noqa: E402
from scripts.lib import conf, main_publish  # noqa: E402
from scripts.lib.land_main import CommandTimeLimit  # noqa: E402
from scripts.lib.user_zone import user_zone  # noqa: E402
from scripts.whoami import agent_accounts  # noqa: E402
from scripts.whoami import note_file  # noqa: E402

COMMAND = "new-account"
SCRIPT = "~/.claude/scripts/lib/py ~/.claude/scripts/accounts/new_account.py"
SHELL_MODULES = (Path("modules/linux/shell.nix"), Path("modules/darwin/shell.nix"))
# Step text starts after the mark, the number and the 14-column title.
INDENT = " " * 23

STATUSLINE_PALETTE = (
    "black", "red", "green", "yellow", "blue", "magenta", "cyan", "white",
    "bright-black", "bright-red", "bright-green", "bright-yellow", "bright-blue",
    "bright-magenta", "bright-cyan", "bright-white",
    "orange", "purple", "pink", "teal", "brown", "mauve",
)
STATUSLINE_EXCLUDED_COLORS = frozenset({
    "black", "white", "bright-black", "bright-white",
    "red", "green", "yellow", "bright-red", "bright-green", "bright-yellow",
})


@dataclass(frozen=True)
class Step:
    done: bool
    text: str


@dataclass(frozen=True)
class NewAccount:
    account: note_file.NumberedAccountLabel

    @property
    def tool(self) -> Literal["claude", "codex"]:
        return self.account.tool

    @property
    def number(self) -> int:
        return self.account.number

    @property
    def label(self) -> str:
        return self.account.label

    @property
    def folder(self) -> str:
        return f"~/.{self.label}"


@dataclass(frozen=True)
class HomeLogin:
    login: str


@dataclass(frozen=True)
class NoHomeLogin:
    """No readable login is held by this account's home."""


def parse_account(tool: str, name: str) -> NewAccount:
    parsed = note_file.parse_account_label(name)
    if tool not in ("claude", "codex"):
        raise accounts.AccountsError(f"new_account: the type is claude or codex, not {tool}")
    if not isinstance(parsed, note_file.NumberedAccountLabel) or parsed.tool != tool:
        raise accounts.AccountsError(f"new_account: name a {tool} account {tool}N, such as {tool}4, not {name}")
    return NewAccount(parsed)


def notes_directory() -> Path:
    return note_file.notes_dir()


def note_path(account: NewAccount) -> Path:
    directory = notes_directory()
    canonical = directory / note_file.note_name(account.label)
    legacy = directory / f"{account.tool} {account.number}.md"
    return legacy if not canonical.exists() and legacy.exists() else canonical


def note_login(account: NewAccount) -> str | None:
    path = note_path(account)
    note = note_file.read_note(path) if path.exists() else None
    return note.get("login") if isinstance(note, note_file.Note) else None


def _home_login(tool: str, home: Path) -> str | None:
    if tool == "codex":
        return agent_accounts.codex_email_on_disk(home) if (home / "auth.json").is_file() else None
    return agent_accounts.claude_on_disk(home).email if home.is_dir() else None


def home_login(account: NewAccount) -> HomeLogin | NoHomeLogin:
    """Read the login held by the account's own folder."""
    login = _home_login(account.tool, accounts.accounts_home() / f".{account.label}")
    return HomeLogin(login) if login else NoHomeLogin()


def note_holding(login: str, account: NewAccount) -> str | None:
    """The name of another account note that holds this login."""
    for other in sorted(notes_directory().glob("*.md")):
        note = note_file.read_note(other)
        held = note.get("login") if isinstance(note, note_file.Note) else None
        if held is not None and held.casefold() == login.casefold() and other != note_path(account):
            return other.name
    return None


def note_step(account: NewAccount, identity: HomeLogin | NoHomeLogin) -> Step:
    path = note_path(account)
    if path.exists():
        return Step(True, f"account note {path}")
    if isinstance(identity, NoHomeLogin):
        return Step(False, f"{account.label} needs its login before its account note")
    holder = note_holding(identity.login, account)
    if holder is not None:
        return Step(False, f"{holder} already holds that login; one login, one account")
    today = datetime.now(user_zone()).strftime("%Y-%m-%d")
    text = "\n".join((
        "---", f'date_created: "[[{today}]]"', f'date_modified: "[[{today}]]"', f"login: {identity.login}",
        "return:", '  - "[[agents.base]]"', "state: inactive",
        "weekly_remaining_usage: null", "weekly_usage_checked_at: null", "---", "",
    ))
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=".new-account-",
                                     suffix=".md", delete=False) as handle:
        _ = handle.write(text)
    _ = Path(handle.name).replace(path)
    return Step(True, f"wrote account note {path}")


def settings_entries(account: NewAccount) -> list[tuple[str, str]]:
    """Each settings.json list a Claude account folder needs, with its entry."""
    return [("permissions.allow", f"Read({account.folder}/projects/**/tool-results/**)"),
            ("permissions.allow", f"Edit({account.folder}/**)"),
            ("sandbox.filesystem.allowWrite", account.folder)]


def _settings_list(settings: object, dotted: str) -> list[str]:
    value: object = settings
    for key in dotted.split("."):
        value = cast(dict[str, object], value).get(key) if isinstance(value, dict) else None
    return [str(item) for item in cast(list[object], value)] if isinstance(value, list) else []


def _covers(where: str, rule: str, entry: str) -> bool:
    """Read and Edit rules are gitignore globs; the Linux sandbox skips a write entry with a wildcard."""
    if where.startswith("sandbox.") and sys.platform != "darwin":
        return rule == entry
    return fnmatch.fnmatchcase(entry, rule)


def settings_path() -> Path:
    return accounts.main_config_dir() / "settings.json"


def missing_settings(account: NewAccount) -> list[tuple[str, str]]:
    settings = cast(object, json.loads(settings_path().read_text(encoding="utf-8")))
    return [(where, entry) for where, entry in settings_entries(account)
            if not any(_covers(where, rule, entry) for rule in _settings_list(settings, where))]


def write_settings(account: NewAccount) -> list[Path]:
    """Add the missing entries; Claude Code writes this file as two-space JSON."""
    path = settings_path()
    settings = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
    for where, entry in missing_settings(account):
        target: dict[str, object] = settings
        *parents, last = where.split(".")
        for key in parents:
            target = cast(dict[str, object], target.setdefault(key, {}))
        cast(list[str], target.setdefault(last, [])).append(entry)
    temporary = path.with_name(".settings.new-account.tmp")
    try:
        _ = temporary.write_text(json.dumps(settings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        _ = temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return [path]


class NightlyReviewPermissions(TypedDict):
    deny: list[str]


class NightlyReviewSettings(TypedDict):
    disableAgentView: NotRequired[bool]
    permissions: NightlyReviewPermissions


def nightly_review_path() -> Path:
    return accounts.main_config_dir() / "scripts" / "nightly_review" / "settings.json"


def nightly_entry(account: NewAccount) -> str:
    return f"Edit({account.folder}/**)"


def nightly_review_step(account: NewAccount) -> Step:
    path = nightly_review_path()
    try:
        settings = cast(NightlyReviewSettings, json.loads(path.read_text(encoding="utf-8")))
        deny = settings["permissions"]["deny"]
        if nightly_entry(account) not in deny:
            deny.append(nightly_entry(account))
            temporary = path.with_name(".settings.new-account.tmp")
            try:
                _ = temporary.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
                _ = temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
    except (OSError, ValueError, KeyError, TypeError) as error:
        return Step(False, f"could not update {path}: {error}")
    return Step(True, f"nightly review cannot edit {account.folder}")


def statusline_path() -> Path:
    return accounts.main_config_dir() / "config" / "statusline.conf"


def statusline_color(account: NewAccount) -> str | None:
    try:
        return conf.read(statusline_path()).values().get(f"account.{account.label}")
    except (OSError, UnicodeError, conf.Unusable):
        return None


def statusline_color_step(account: NewAccount) -> Step:
    path = statusline_path()
    try:
        text = path.read_bytes().decode("utf-8")
        entries = conf.read(path).values()
    except FileNotFoundError:
        return Step(True, f"{account.label} stays uncolored (no status line config {path})")
    except (OSError, UnicodeError, conf.Unusable) as error:
        return Step(False, f"could not update {path}: {error}")

    lines = text.splitlines(keepends=True)
    insertion = max((setting.line + 1 for key, setting in conf.settings(text).items()
                     if key.startswith("account.")), default=len(lines))
    key = f"account.{account.label}"
    if key in entries:
        return Step(True, f"status line color {entries[key]} for {account.label}")

    def visible_colors(prefix: str) -> set[str]:
        return {color.css.lower() for key, value in entries.items() if key.startswith(prefix)
                if isinstance(color := accounts.account_color(value), accounts.AccountColor)}

    palette = {name: color.css.lower() for name in STATUSLINE_PALETTE
               if name not in STATUSLINE_EXCLUDED_COLORS
               if isinstance(color := accounts.account_color(name), accounts.AccountColor)}
    account_colors = visible_colors("account.")
    role_colors = visible_colors("role.")
    color = next((name for name, visible in palette.items() if visible not in account_colors | role_colors), "")
    if not color:
        color = next((name for name, visible in palette.items() if visible not in account_colors), "")
    if not color:
        return Step(True, f"{account.label} stays uncolored (no unused status line color)")

    prefix = "\n" if insertion and not lines[insertion - 1].endswith(("\n", "\r")) else ""
    lines.insert(insertion, f"{prefix}{key}={color}\n")
    try:
        permissions = path.stat().st_mode & 0o7777
        temporary = path.with_name(".statusline.new-account.tmp")
        try:
            _ = temporary.write_text("".join(lines), encoding="utf-8", newline="")
            os.chmod(temporary, permissions)
            _ = temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    except OSError as error:
        return Step(False, f"could not update {path}: {error}")
    return Step(True, f"status line color {color} for {account.label}")


def nixos_repository() -> Path | None:
    """The nixos checkout that holds both machines' shell modules."""
    account_config = conf.read("accounts")
    for repository in (Path(account_config.text("nixos_repository_root")),
                       Path(account_config.text("home_nixos_repository_root")).expanduser()):
        if all((repository / module).is_file() for module in SHELL_MODULES):
            return repository
    return None


def alias_line(name: str, command: str) -> str:
    key = f'"{name}"' if "-" in name else name
    return f'      {key} = "{command}";'


def wanted_aliases(account: NewAccount) -> list[tuple[str, str]]:
    return [(account.label, f"~/.claude/scripts/lib/py ~/.claude/scripts/accounts/accounts.py exec {account.label}"),
            (COMMAND, SCRIPT)]


def _alias_defined(text: str, name: str) -> bool:
    return re.search(rf'^\s*"?{re.escape(name)}"?\s*=', text, re.MULTILINE) is not None


def add_aliases(text: str, account: NewAccount) -> str | None:
    """Put each missing alias after the last alias of its kind; None when there is no place."""
    lines = text.splitlines(keepends=True)
    for name, command in wanted_aliases(account):
        if _alias_defined("".join(lines), name):
            continue
        kind = rf"{account.tool}\d+" if name == account.label else r"(?:claude|codex)\d*"
        anchors = [index for index, line in enumerate(lines) if re.match(rf'\s*{kind}\s*=\s*"', line)]
        if not anchors:
            return None
        lines.insert(anchors[-1] + 1, alias_line(name, command) + "\n")
    return "".join(lines)


def alias_live(name: str) -> bool:
    """Whether a new interactive zsh on this machine knows the command."""
    limit = conf.read("accounts").whole("new_account.ssh_seconds")
    try:
        found = subprocess.run(["zsh", "-ic", f"whence -w {shlex.quote(name)}"], capture_output=True,
                               text=True, timeout=limit, check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return found.returncode == 0


# One machine's state. The wizard reads it here directly, and on the Mac over ssh.

class FoldersReport(TypedDict):
    problems: list[str]


class LoginReport(TypedDict):
    login: str | None
    others: dict[str, str]


class FilesReport(TypedDict):
    missing_settings: list[list[str]]
    nightly: bool
    color: bool
    note: bool
    command: bool


Report = FoldersReport | LoginReport | FilesReport
Kind = Literal["folders", "folder", "login", "files"]


def other_logins(account: NewAccount) -> dict[str, str]:
    """The login of each other numbered home of the same tool on this machine."""
    logins: dict[str, str] = {}
    for home in sorted(accounts.accounts_home().glob(f".{account.tool}[0-9]*")):
        label = home.name[1:]
        if label != account.label and re.fullmatch(rf"{account.tool}\d+", label) and home.is_dir():
            login = _home_login(account.tool, home)
            if login:
                logins[label] = login
    return logins


def local_report(kind: Kind, account: NewAccount) -> Report:
    if kind == "folders":
        return FoldersReport(problems=accounts.setup(account.label))
    if kind == "folder":
        exists = (accounts.accounts_home() / f".{account.label}").is_dir()
        return FoldersReport(problems=[] if exists else [f"{account.folder} is missing"])
    if kind == "login":
        identity = home_login(account)
        return LoginReport(login=identity.login if isinstance(identity, HomeLogin) else None,
                           others=other_logins(account))
    nightly = nightly_review_path()
    return FilesReport(
        missing_settings=[[where, entry] for where, entry in missing_settings(account)] if account.tool == "claude" else [],
        nightly=account.tool != "claude" or (nightly.is_file() and nightly_entry(account) in nightly.read_text(encoding="utf-8")),
        color=account.tool != "claude" or statusline_color(account) is not None,
        note=note_login(account) is not None,
        command=alias_live(account.label))


def mac_report(kind: Kind, account: NewAccount) -> Report:
    """Run `local` on the Mac; a failure stops the wizard with the reason."""
    limit = CommandTimeLimit(conf.read("accounts").whole("new_account.codex_setup_seconds")
                             if (kind, account.tool) == ("folders", "codex") else conf.read("accounts").whole("new_account.ssh_seconds"))
    done = main_publish.ssh(f"{SCRIPT} local {kind} {account.label}", ssh_program="ssh", time_limit=limit)
    if isinstance(done, str) or done.returncode:
        reason = done if isinstance(done, str) else main_publish.first_line(done)
        raise WizardStop(f"Mac: could not read {kind}: {reason}")
    return cast(Report, json.loads(done.stdout))


# The wizard.

class WizardStop(Exception):
    """A step cannot finish in this run; the message says why."""


@dataclass(frozen=True)
class Done:
    text: str


@dataclass(frozen=True)
class Open:
    text: str


@dataclass(frozen=True)
class WizardStep:
    title: str
    check: Callable[[], Done | None]
    act: Callable[[], Done | Open]
    would: Callable[[], str]


@dataclass(frozen=True)
class Effects:
    """Everything the wizard does outside this process, so tests can replace it."""
    ask: Callable[[str], str]
    say: Callable[[str], None]
    run: Callable[[list[str]], int]
    here: Callable[[Kind, NewAccount], Report]
    mac: Callable[[Kind, NewAccount], Report]
    publish: Callable[[str, Callable[[], list[Path]]], str]
    commit_nixos: Callable[[str, Path, list[Path]], str]


NIXOS_SUBJECT = "feat(shell): add the "
COLD_KEYS = "if the GitHub keys are cold, run github-warmup first"


def publish_main(message: str, write: Callable[[], list[Path]]) -> str:
    """Commit the written files on main, push them, and pull the Mac."""
    checkout = accounts.main_config_dir()
    main_publish.ready(checkout)
    paths = write()
    changed = [str(path) for path in paths
               if main_publish.git(checkout, "diff", "--quiet", "HEAD", "--", str(path)).returncode]
    if changed:
        committed = main_publish.git(checkout, "commit", "-q", "--only", "-m", message, "--", *changed)
        if committed.returncode:
            raise main_publish.Refusal(f"git commit: {main_publish.first_line(committed)}")
    pushed, detail = main_publish.push(checkout)
    if not pushed:
        raise main_publish.Refusal(f"{detail}; {COLD_KEYS}")
    pulled = main_publish.pull_mac(checkout, ssh_program="ssh")
    if isinstance(pulled, main_publish.MacPullFailed):
        main_publish.queue_pull_only(COMMAND, pulled.reason)
        return f"committed and pushed; the Mac pull waits ({pulled.reason})"
    return "committed and pushed"


def _nixos_git(repository: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repository), *args], capture_output=True, text=True, check=False)


def _unpushed_nixos(repository: Path) -> list[str]:
    """Subjects on nixos main that origin does not have; stop when one is not a new-account commit."""
    listed = _nixos_git(repository, "log", "--format=%s", "origin/main..HEAD")
    if listed.returncode:
        raise WizardStop(f"nixos: {main_publish.first_line(listed)}")
    subjects = listed.stdout.splitlines()
    others = [subject for subject in subjects if not subject.startswith(NIXOS_SUBJECT)]
    if others:
        raise WizardStop(f"nixos main holds {len(others)} other commit(s) that origin does not have; push them by hand")
    return subjects


def commit_nixos(message: str, repository: Path, paths: list[Path]) -> str:
    """Commit the changed shell modules on nixos main, then push each new-account commit that origin lacks."""
    branch = _nixos_git(repository, "branch", "--show-current").stdout.strip()
    if branch != "main":
        raise WizardStop(f"nixos: {repository} is on {branch or 'no branch'}, not main")
    _ = _unpushed_nixos(repository)
    if paths:
        committed = _nixos_git(repository, "commit", "-q", "--only", "-m", message, "--", *map(str, paths))
        if committed.returncode:
            raise WizardStop(f"nixos commit: {main_publish.first_line(committed)}")
    if not _unpushed_nixos(repository):
        return "origin has it"
    pushed = _nixos_git(repository, "push", "-q", "origin", "HEAD:main")
    if pushed.returncode:
        raise WizardStop(f"nixos push: {main_publish.first_line(pushed)}; {COLD_KEYS}")
    return "committed and pushed"


def run_attached(command: list[str]) -> int:
    return subprocess.run(command, check=False).returncode


def terminal_effects() -> Effects:
    def ask(prompt: str) -> str:
        try:
            return input(prompt)
        except EOFError:
            return ""
    return Effects(ask=ask, say=print, run=run_attached, here=local_report, mac=mac_report,
                   publish=publish_main, commit_nixos=commit_nixos)


def _yes(answer: str, *, default: bool) -> bool:
    answer = answer.strip().lower()
    return default if not answer else answer in ("y", "yes")


@dataclass
class Wizard:
    account: NewAccount
    given_login: str | None
    effects: Effects
    dry_run: bool = False

    def say(self, text: str) -> None:
        for line in text.splitlines():
            self.effects.say(f"{INDENT}{line}")

    def login(self, report: Report) -> str | None:
        return cast(LoginReport, report)["login"]

    def expected_login(self) -> str | None:
        return note_login(self.account)

    def same(self, first: str | None, second: str | None) -> bool:
        return first is not None and second is not None and first.casefold() == second.casefold()

    def changed(self, before: dict[str, str], after: dict[str, str]) -> list[str]:
        return [label for label, login in before.items() if not self.same(login, after.get(label))]

    def login_command(self) -> list[str]:
        directory = str(accounts.accounts_home() / f".{self.account.label}")
        if self.account.tool == "codex":
            return ["env", f"CODEX_HOME={directory}", "codex", "login"]
        return ["env", "-u", "CLAUDE_CODE_OAUTH_TOKEN", f"CLAUDE_CONFIG_DIR={directory}", "claude", "auth", "login"]

    def mac_login_command(self) -> str:
        if self.account.tool == "codex":
            return f'env CODEX_HOME="$HOME/.{self.account.label}" codex login'
        return f'env -u CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CONFIG_DIR="$HOME/.{self.account.label}" claude auth login'

    def logout_command(self) -> str:
        if self.account.tool == "codex":
            return f"env CODEX_HOME={self.account.folder} codex logout"
        return f"env CLAUDE_CONFIG_DIR={self.account.folder} claude auth logout"

    def site(self) -> str:
        return "chatgpt.com" if self.account.tool == "codex" else "claude.ai"

    def enter(self) -> None:
        _ = self.effects.ask(f"{INDENT}Press Enter when done. ")

    # 1 Folders
    def folders_check(self) -> Done | None:
        if self.dry_run:
            missing = [report("folder", self.account) for report in (self.effects.here, self.effects.mac)]
            return None if any(cast(FoldersReport, report)["problems"] for report in missing) else Done(
                f"{self.account.folder} is on natedev and the Mac")
        for where, report in (("natedev", self.effects.here), ("Mac", self.effects.mac)):
            problems = cast(FoldersReport, report("folders", self.account))["problems"]
            if problems:
                raise WizardStop(f"{where}: " + "; ".join(problems))
        return Done(f"{self.account.folder} made on natedev and the Mac")

    def folders_would(self) -> str:
        setup = " and set up its Codex home" if self.account.tool == "codex" else ""
        return f"make {self.account.folder}{setup} on natedev and the Mac"

    def settings_would(self) -> str:
        missing = cast(FilesReport, self.effects.here("files", self.account))["missing_settings"]
        lines = "\n".join(f"+ {where:<31} {entry}" for where, entry in missing)
        return f"ask y/N for {len(missing)} settings.json lines, then commit, push and pull the Mac\n{lines}"

    def nixos_would(self) -> str:
        repository = nixos_repository()
        texts = [(repository / module).read_text(encoding="utf-8") for module in SHELL_MODULES] if repository else []
        lines = "\n".join(f"+ {alias_line(name, command).strip()}" for name, command in wanted_aliases(self.account)
                          if not texts or not all(_alias_defined(text, name) for text in texts))
        return f"ask y/N for the nixos lines, commit and push nixos, then ask for a rebuild on each machine\n{lines}"

    # Claude 2 and 3: the browser and the login on natedev
    def here_login_check(self) -> Done | None:
        report = cast(LoginReport, self.effects.here("login", self.account))
        login = report["login"]
        if login is None:
            return None
        holder = next((label for label, other in report["others"].items() if self.same(other, login)), None)
        holder = holder or note_holding(login, self.account)
        if holder is not None:
            raise WizardStop(f"{self.account.folder} holds the {holder} login. Run `{self.logout_command()}`, "
                             + f"then run {COMMAND} {self.account.label} again and sign in as the new account.")
        return Done(f"natedev {self.account.folder} logged in as {login} (a new login)")

    def here_browser_act(self) -> Done | Open:
        self.say(f"natedev: in your browser, sign out of {self.site()}, then sign in as the new account.")
        self.enter()
        return Done(f"natedev: signed in to {self.site()} as the new account")

    def here_login_act(self) -> Done | Open:
        before = cast(LoginReport, self.effects.here("login", self.account))["others"]
        if self.effects.run(self.login_command()):
            return Open(f"the {self.account.tool} login did not finish")
        after = cast(LoginReport, self.effects.here("login", self.account))
        moved = self.changed(before, after["others"])
        if moved:
            return Open(f"the {', '.join(moved)} login changed during this login; log in to it again")
        return self.here_login_check() or Open(f"{self.account.folder} is not logged in")

    # Claude 4: the account note
    def note_check(self) -> Done | None:
        noted = self.expected_login()
        return Done(f"{note_path(self.account).name} holds the login; the footer says {self.account.label}") if noted else None

    def note_act(self) -> Done | Open:
        login = self.given_login if self.account.tool == "codex" else self.login(self.effects.here("login", self.account))
        if login is None:
            return Open(f"name its login: {COMMAND} {self.account.label} <login>")
        step = note_step(self.account, HomeLogin(login))
        return Done(f"{note_path(self.account).name} written; the footer now says {self.account.label}") if step.done else Open(step.text)

    # Mac browser and login
    def mac_login_check(self) -> Done | None:
        expected = self.expected_login()
        login = self.login(self.effects.mac("login", self.account))
        if login is None or expected is None:
            return None
        if not self.same(login, expected):
            raise WizardStop(f"the Mac {self.account.folder} holds another login. On the Mac, run "
                             + f"`{self.logout_command()}`, then run {COMMAND} {self.account.label} again.")
        return Done(f"Mac {self.account.folder} logged in as {login}")

    def mac_browser_act(self) -> Done | Open:
        login = self.expected_login() or "the new account"
        self.say(f"Mac: in your browser, sign out of {self.site()}, then sign in as {login}.")
        self.enter()
        return Done(f"Mac: signed in to {self.site()} as {login}")

    def mac_login_act(self) -> Done | Open:
        before = cast(LoginReport, self.effects.mac("login", self.account))["others"]
        self.say(f"Mac: in a terminal on the Mac, run:\n    {self.mac_login_command()}")
        self.enter()
        after = cast(LoginReport, self.effects.mac("login", self.account))
        moved = self.changed(before, after["others"])
        if moved:
            return Open(f"the Mac {', '.join(moved)} login changed during this login; log in to it again")
        done = self.mac_login_check()
        return Done(f"{done.text}; no other login changed") if done else Open(f"the Mac {self.account.folder} is not logged in")

    # Claude 7: settings.json
    def settings_check(self) -> Done | None:
        for report in (self.effects.here("files", self.account), self.effects.mac("files", self.account)):
            if cast(FilesReport, report)["missing_settings"]:
                return None
        return Done(f"~/.claude/settings.json covers {self.account.folder} on natedev and the Mac")

    def settings_act(self) -> Done | Open:
        missing = cast(FilesReport, self.effects.here("files", self.account))["missing_settings"]
        if missing:
            self.say(f"~/.claude/settings.json needs {len(missing)} lines on each machine:")
            self.say("\n".join(f"+ {where:<31} {entry}" for where, entry in missing))
            if not _yes(self.effects.ask(f"{INDENT}Write these lines on natedev and the Mac? [y/N] "), default=False):
                return Open("settings.json is unchanged. Sessions on this account cannot write their folder.")
        try:
            result = self.effects.publish(f"new-account({self.account.label}): settings.json lines",
                                          lambda: write_settings(self.account))
        except (main_publish.Refusal, OSError) as error:
            return Open(f"settings.json: {error}")
        return self.settings_check() or Open(f"settings.json: {result}")

    # Claude 8: nightly review rule and footer color
    def config_check(self) -> Done | None:
        for report in (self.effects.here("files", self.account), self.effects.mac("files", self.account)):
            files = cast(FilesReport, report)
            if not (files["nightly"] and files["color"]):
                return None
        return Done(f"nightly review deny rule, footer color {statusline_color(self.account)}; committed and pushed")

    def config_act(self) -> Done | Open:
        def write() -> list[Path]:
            for step in (nightly_review_step(self.account), statusline_color_step(self.account)):
                if not step.done:
                    raise main_publish.Refusal(step.text)
            return [nightly_review_path(), statusline_path()]
        try:
            result = self.effects.publish(f"new-account({self.account.label}): nightly review rule and footer color", write)
        except (main_publish.Refusal, OSError) as error:
            return Open(f"config: {error}")
        return self.config_check() or Open(f"config: {result}")

    # Rebuild: the nixos alias lines, then a rebuild on each machine
    def command_check(self) -> Done | None:
        here = cast(FilesReport, self.effects.here("files", self.account))["command"]
        mac = cast(FilesReport, self.effects.mac("files", self.account))["command"]
        return Done(f"the {self.account.label} command works on natedev and the Mac") if here and mac else None

    def nixos_act(self) -> Open | None:
        repository = nixos_repository()
        if repository is None:
            return Open(f"no nixos checkout holds {' and '.join(map(str, SHELL_MODULES))}")
        modules = [repository / module for module in SHELL_MODULES]
        texts = {module: module.read_text(encoding="utf-8") for module in modules}
        changes = {module: add_aliases(text, self.account) for module, text in texts.items()}
        if any(change is None for change in changes.values()):
            lines = "\n".join(alias_line(name, command) for name, command in wanted_aliases(self.account))
            return Open(f"no alias of this kind to follow in the shell modules; add by hand:\n{lines}")
        changed = [module for module in modules if changes[module] != texts[module]]
        message = f"{NIXOS_SUBJECT}{self.account.label} account command"
        if not changed:
            try:
                result = self.effects.commit_nixos(message, repository, [])
            except WizardStop as error:
                return Open(str(error))
            self.say(f"nixos: the lines are in place; {result}.")
            return None
        self.say(f"nixos: add to {', '.join(str(module.relative_to(repository)) for module in changed)}:")
        self.say("\n".join(f"+ {alias_line(name, command).strip()}" for name, command in wanted_aliases(self.account)
                           if not all(_alias_defined(texts[module], name) for module in changed)))
        if not _yes(self.effects.ask(f"{INDENT}Add these lines, commit and push nixos? [y/N] "), default=False):
            return Open("nixos is unchanged. The command needs these lines and a rebuild.")
        for module in changed:
            _ = module.write_text(cast(str, changes[module]), encoding="utf-8")
        try:
            _ = self.effects.commit_nixos(message, repository, changed)
        except WizardStop as error:
            return Open(str(error))
        return None

    def rebuild_act(self) -> Done | Open:
        stopped = self.nixos_act()
        if stopped is not None:
            return stopped
        self.say(f"The {self.account.label} command comes from nixos. Each machine needs a rebuild.")
        if not cast(FilesReport, self.effects.here("files", self.account))["command"]:
            if _yes(self.effects.ask(f"{INDENT}natedev: rebuild now? sudo asks for your password.  [Y/n] "), default=True):
                _ = self.effects.run(["rebuild"])
        if not cast(FilesReport, self.effects.mac("files", self.account))["command"]:
            if _yes(self.effects.ask(f"{INDENT}Mac: rebuild now? sudo asks for your password.  [Y/n] "), default=True):
                _ = self.effects.run(["zsh", "-ic", "macrebuild"])
        return self.command_check() or Open(f"the {self.account.label} command is not live yet; rebuild the machine that lacks it")

    # Check
    def final_check(self) -> Done | None:
        problems = (accounts.check(self.account.label) if self.account.tool == "codex" else
                    [] if isinstance(accounts.account_directory_readiness(self.account.label), accounts.AccountDirectoryReady)
                    else [f"natedev {self.account.folder} is not ready"])
        if problems or not cast(FilesReport, self.effects.mac("files", self.account))["note"]:
            return None
        if self.account.tool == "codex":
            return Done(f"{self.account.label} command and Accounts row on both machines; a spare until "
                        + f"accounts.py swap workers {self.account.label}")
        return Done(f"{self.account.label} command, footer name and Accounts row on both machines")

    def final_act(self) -> Done | Open:
        return self.final_check() or Open(f"{self.account.label} is not ready yet; Hana console, Accounts shows why")

    def steps(self) -> list[WizardStep]:
        here_login_text = f"run `{' '.join(self.login_command())}` on natedev"
        mac_login_text = f"show `{self.mac_login_command()}` for a Mac terminal, then wait for Enter"
        login = WizardStep("Log in", self.here_login_check, self.here_login_act, lambda: here_login_text)
        note = WizardStep("Account note", self.note_check, self.note_act,
                          lambda: f"write {note_path(self.account).name} with {self.given_login or 'the new login'}")
        mac_login = WizardStep("Log in", self.mac_login_check, self.mac_login_act, lambda: mac_login_text)
        rebuild = WizardStep("Rebuild", self.command_check, self.rebuild_act, self.nixos_would)
        check = WizardStep("Check", self.final_check, self.final_act, lambda: "check the account on both machines")
        # folders_check builds the folders; it stops the run with the problems it cannot repair.
        folders = WizardStep("Folders", self.folders_check, lambda: Open("folders"), self.folders_would)
        if self.account.tool == "codex":
            def codex_login_act() -> Done | Open:
                _ = self.here_browser_act()
                return self.here_login_act()

            def codex_mac_login_act() -> Done | Open:
                _ = self.mac_browser_act()
                return self.mac_login_act()
            return [note, folders, WizardStep("Log in", self.here_login_check, codex_login_act, lambda: here_login_text),
                    WizardStep("Log in", self.mac_login_check, codex_mac_login_act, lambda: mac_login_text), rebuild, check]
        browser = f"ask you to sign in to {self.site()} as the new account in your browser on "
        here_browser = WizardStep("Browser", lambda: self.here_login_check() and Done(
            f"natedev: signed in to {self.site()} as the new account"), self.here_browser_act, lambda: browser + "natedev")
        mac_browser = WizardStep("Browser", lambda: self.mac_login_check() and Done(
            f"Mac: signed in to {self.site()} as {self.expected_login()}"), self.mac_browser_act, lambda: browser + "the Mac")
        return [folders, here_browser, login, note, mac_browser, mac_login,
                WizardStep("Settings", self.settings_check, self.settings_act, self.settings_would),
                WizardStep("Config", self.config_check, self.config_act,
                           lambda: "add the nightly review rule and the footer color, then commit, push and pull the Mac"),
                rebuild, check]


def row(mark: str, number: int, title: str, text: str) -> str:
    first, *rest = text.splitlines() or [""]
    return "\n".join([f"  {mark}  {number:>2}  {title:<14}{first}", *(f"{INDENT}{line}" for line in rest)])


def run_wizard(wizard: Wizard) -> int:
    say = wizard.effects.say
    account = wizard.account
    steps = wizard.steps()
    tool = "Codex" if account.tool == "codex" else "Claude"
    title = f"  New account: {account.label} ({tool})"
    say(f"{title}{'natedev and the Mac':>{91 - len(title)}}")
    say("  " + "─" * 89)
    if wizard.dry_run:
        return dry_run(wizard, steps)
    for number, step in enumerate(steps, 1):
        try:
            done = step.check()
            if done is None:
                say(row("▶", number, step.title, ""))
                result = step.act()
                done = result if isinstance(result, Done) else None
                if done is None:
                    raise WizardStop(result.text)
        except WizardStop as stop:
            say(row(" ", number, "", str(stop)))
            say(f"  Step {number} of {len(steps)}. Run {COMMAND} {account.label} again to continue here.")
            say("  No token or secret is shown. Each change to settings.json or nixos asks first.")
            return 1
        say(row("✓", number, step.title, done.text))
    say(f"  {account.label} is ready. Hana console, Accounts shows its row.")
    return 0


def dry_run(wizard: Wizard, steps: list[WizardStep]) -> int:
    """Run each check on both machines and say what each open step would do; ask, log in and write nothing."""
    say = wizard.effects.say
    for number, step in enumerate(steps, 1):
        try:
            done = step.check()
        except WizardStop as stop:
            say(row("!", number, step.title, str(stop)))
            continue
        if done is not None:
            say(row("✓", number, step.title, done.text))
        else:
            say(row("·", number, step.title, "would " + step.would()))
    say(f"  Dry run: no question, no login and no write. Run {COMMAND} {wizard.account.label} to add it.")
    return 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["local"]:
        parser = argparse.ArgumentParser(prog="new_account.py local")
        _ = parser.add_argument("kind", choices=("folders", "folder", "login", "files"))
        _ = parser.add_argument("label")
        options = parser.parse_args(argv[1:])
        parsed = note_file.parse_account_label(cast(str, options.label))
        if not isinstance(parsed, note_file.NumberedAccountLabel):
            print(f"new_account: not an account label: {cast(str, options.label)}", file=sys.stderr)
            return 2
        print(json.dumps(local_report(cast(Kind, options.kind), NewAccount(parsed))))
        return 0
    parser = argparse.ArgumentParser(prog=COMMAND, description="Add a Claude or Codex account on natedev and the Mac.")
    _ = parser.add_argument("name", help="claudeN, or codexN with its login")
    _ = parser.add_argument("login", nargs="?")
    _ = parser.add_argument("--dry-run", action="store_true", help="read both machines and show each step; change nothing")
    dry = "--dry-run" in argv
    argv = [argument for argument in argv if argument != "--dry-run"]
    given_tool = argv[0] if argv[:1] in (["claude"], ["codex"]) and len(argv) > 1 else None
    options = parser.parse_args(argv[1:] if given_tool else argv)
    try:
        parsed = note_file.parse_account_label(cast(str, options.name))
        tool = given_tool or (parsed.tool if isinstance(parsed, note_file.NumberedAccountLabel) else "claude")
        account = parse_account(tool, cast(str, options.name))
    except accounts.AccountsError as error:
        print(error, file=sys.stderr)
        return 2
    if sys.platform == "darwin" or not (dry or sys.stdin.isatty()):
        print(f"{COMMAND}: run it in a terminal on natedev; it drives the Mac over ssh.", file=sys.stderr)
        return 2
    return run_wizard(Wizard(account, cast(str | None, options.login), terminal_effects(), dry_run=dry))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
