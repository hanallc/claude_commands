"""Judge real Git trees with fake Cargo, without changing the caller's index."""
from __future__ import annotations

from scripts.lib.helper_tree_test_support import VERIFY_HELPERS, copy_helpers, verify_test_environment

from scripts.build_queue.admission_test_support import caller_admission, caller_provider_controls, private_caller_provider
from scripts.build_queue import placement
from scripts.lib.berth_test_support import write_unconfigured_berth
from scripts.lib.py_floor_test_support import seed_interpreter_cache
from scripts.copies import copies
from scripts.lib import conf
from scripts.lib.build_copies_test_support import private_copy_config
from unittest import mock

from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, config_environment, write_config_fixture

import json
import os
from pathlib import Path
import subprocess
import shutil
import sys
import tempfile
from typing import ClassVar, TypedDict, cast, override
import unittest

from scripts.lint.memory_test_support import fake_memory_readings
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.direct import verify_lint_scope_test_support as lint_support
from scripts.direct.verify_machine_pin_test_support import machine_pin

VERIFY = Path(__file__).with_name("verify.sh")
SCRIPTS = VERIFY.parent.parent


class DocPassRecord(TypedDict):
    repo_top: str
    tree_id: str
    time: str
    call_id: str


class CargoDocCall(TypedDict):
    args: list[str]
    rustdocflags: str
    call_id: str
    cwd: str
    sources: dict[str, str]
    notes_present: bool
    target: str


CARGO_STUB = r'''
import json
import os
from pathlib import Path
import subprocess
import shutil
import sys

arguments = sys.argv[1:]
if arguments[:1] == ["metadata"]:
    print(os.environ["TEST_METADATA"])
elif arguments[:1] == ["doc"]:
    with Path(os.environ["TEST_CARGO_EVENTS"]).open("a", encoding="utf-8") as output:
        output.write(json.dumps({"args": arguments, "rustdocflags": os.environ.get("RUSTDOCFLAGS", ""),
                                 "call_id": os.environ.get("BUILDLOG_CALL_ID", ""),
                                 "cwd": str(Path.cwd()),
                                 "target": os.environ.get("CARGO_TARGET_DIR", ""),
                                 "sources": {name: Path(name).read_text(encoding="utf-8")
                                             for name in ("alpha/src/lib.rs", "beta/src/lib.rs")},
                                 "notes_present": Path("notes.md").exists()}) + "\n")
    if "TEST_DOC_SEARCH" in os.environ:
        import signal
        doc = Path(os.environ["CARGO_TARGET_DIR"]) / "doc"
        index = doc / "search.index"
        if os.environ["TEST_DOC_SEARCH"] == "stop":
            index.mkdir(parents=True)
            (index / "broken").write_text("missing column")
            (doc / "other.html").write_text("other crate")
            os.kill(os.getpid(), signal.SIGTERM)
        if (index / "broken").is_file():
            sys.exit("failed to read column from disk")
        index.mkdir(exist_ok=True)
        (index / "entry").write_text("new column")
    if os.environ.get("TEST_EDIT_DURING_DOC"):
        with Path(os.environ["TEST_EDIT_DURING_DOC"]).open("a", encoding="utf-8") as source:
            source.write("// edited during rustdoc\n")
        if os.environ.get("TEST_STAGE_DURING_DOC"):
            stage_environment = {name: value for name, value in os.environ.items()
                                 if name not in {"GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_DIR"}}
            subprocess.run(["git", "-C", os.environ["TEST_ORIGINAL_REPO"], "add", "--",
                            os.environ["TEST_EDIT_DURING_DOC"]], check=True, env=stage_environment)
    raise SystemExit(int(os.environ.get("TEST_DOC_STATUS", "0")))
else:
    raise SystemExit("unexpected cargo invocation: " + repr(arguments))
'''


def install_verify_answers(home: Path, answers: str = "") -> None:
    """Answer the unpinned query in the private shim. Send explicit pins to the queue."""
    shim = home / ".claude/scripts/lib/py"
    first, rest = shim.read_text().split("\n", 1)
    unpinned = 'if [[ ${1:-} == */build_queue/machine_pin_client.py && -z ${FIXTURE_MACHINE_PIN:-} ]]; then exit 0; fi\n'
    _ = shim.write_text(first + "\n" + unpinned + answers + rest)


def use_private_lint_verify(fixture: lint_support.VerifyLintScopeFixture) -> None:
    """Use the scripts in this case's home until the fixture cleans the case."""
    home = Path(fixture.environment["HOME"])
    install_verify_answers(home)
    script = home / ".claude/scripts/direct/verify.sh"
    _ = fixture.enterContext(mock.patch.object(lint_support, "VERIFY", script))


LEARNED: set[int] = set()


def learn_reads(case: unittest.TestCase, installed: Path) -> None:
    """Trial only: name each copied file that this case reads."""
    from scripts.lib.helper_tree_test_support import runtime_files

    watched: dict[int, Path] = {}
    for index, relative in enumerate(runtime_files()):
        path = installed / relative
        if path.is_file() and not path.is_symlink():
            os.utime(path, (1, path.stat().st_mtime))
            watched[index] = path

    def report() -> None:
        new = {index for index, path in watched.items() if path.is_file() and path.stat().st_atime != 1} - LEARNED
        LEARNED.update(new)
        if new:
            case.fail(f"LEARN {len(watched)} {','.join(map(str, sorted(new)))} END")

    case.addCleanup(report)


class VerifyDocFixture(unittest.TestCase):
    verify_script: Path = VERIFY
    root: Path = Path()
    repo: Path = Path()
    records: Path = Path()
    events: Path = Path()
    config: Path = Path()
    environment: dict[str, str] = {}

    fixture_root: ClassVar[Path]
    fixture_seed: ClassVar[Path]
    fixture_environment: ClassVar[dict[str, str]]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="verify-doc-test-")
        cls.addClassCleanup(temporary.cleanup)
        cls.fixture_root = Path(temporary.name) / "case"
        cls.fixture_seed = Path(temporary.name) / "seed"
        cls.fixture_root.mkdir()
        builder = cls()
        builder.root = cls.fixture_root
        builder.build_fixture()
        builder.environment["PYTHONPYCACHEPREFIX"] = str(cls.fixture_root.parent / "bytecode")
        cls.fixture_environment = builder.environment.copy()
        _ = shutil.copytree(cls.fixture_root, cls.fixture_seed, symlinks=True)
        shutil.rmtree(cls.fixture_root)

    @override
    def setUp(self) -> None:
        # Dev-feature tests also instantiate this fixture without setUpClass.
        if "fixture_seed" not in type(self).__dict__ or not self.fixture_seed.exists():
            self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="verify-doc-test-")))
            self.build_fixture()
            learn_reads(self, self.root / "home/.claude")
            self.start_admission()
            return
        self.root = self.fixture_root
        self.addCleanup(shutil.rmtree, self.root)
        _ = shutil.copytree(self.fixture_seed, self.root, symlinks=True)
        self.repo = self.root / "workspace"
        self.records = self.root / "home/.local/state/verify/doc_pass"
        self.events = self.root / "cargo-events.jsonl"
        self.config = self.root / "lint.conf"
        self.environment = self.fixture_environment.copy()
        learn_reads(self, self.root / "home/.claude")
        self.start_admission()

    def start_admission(self) -> None:
        admission = caller_admission(self, self.root, self.environment)
        admission.configure(waiting_pass_seconds=0.05)
        admission.server.host_probe = lambda key: private_caller_provider(admission, self.environment, key)
        _ = caller_provider_controls(self, admission)

    def build_fixture(self) -> None:
        self.repo = self.root / "workspace"
        self.repo.mkdir()
        home = self.root / "home"
        _ = copy_helpers(home, *VERIFY_HELPERS)
        self.records = home / ".local/state/verify/doc_pass"
        self.events = self.root / "cargo-events.jsonl"
        self.config = self.root / "lint.conf"
        _ = write_config_fixture(self.config, "doc=on\nsweep=off\n")
        tools = self.root / "bin"
        tools.mkdir()
        self.executable(tools / "cargo", CARGO_STUB)
        self.executable(tools / "rustc", '#!/bin/sh\nprintf "rustc fixture\\n"\n')
        _ = write_config_fixture(self.root / "build_targets.conf",
            "targets=natedev\nkind.natedev=local\nplatform.natedev=linux\n"
            + "lanes.natedev.workspace=99\n"
            + "# whole: 1..2147483647\nstall_timeout_seconds=120\n")
        for name in ("ssh", "rsync", "scp", "gh", "systemd-run"):
            self.executable(tools / name, "#!/bin/sh\nexit 99\n")
        write_unconfigured_berth(tools)
        for name in ("tmp", "state", "cache", "runtime", "target", "session"):
            (self.root / name).mkdir()
        memory_environment = fake_memory_readings(self.root)
        _ = (self.repo / "Cargo.toml").write_text(
            '[workspace]\nmembers = ["alpha", "beta"]\nresolver = "2"\n', encoding="utf-8",
        )
        packages: list[dict[str, object]] = []
        for name in ("alpha", "beta"):
            member = self.repo / name
            (member / "src").mkdir(parents=True)
            _ = (member / "Cargo.toml").write_text(
                f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n',
                encoding="utf-8",
            )
            source = member / "src/lib.rs"
            _ = source.write_text("pub fn value() {}\n", encoding="utf-8")
            packages.append({"name": name, "id": name, "features": {"default": [], "extra": []},
                             "manifest_path": str(member / "Cargo.toml"),
                             "targets": [{"name": name, "kind": ["lib"], "test": True,
                                          "src_path": str(source), "required-features": []}]})
        self.environment = verify_test_environment()
        _ = self.environment.pop("PYTHONDONTWRITEBYTECODE", None)
        self.environment.update({
            "HOME": str(home), "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
            "PYTHONPYCACHEPREFIX": str(self.root / "bytecode"),
            "LINT_SKIP_SWEEP": "1",
            "TEST_CARGO_EVENTS": str(self.events),
            "TEST_ORIGINAL_REPO": str(self.repo),
            "TEST_METADATA": json.dumps({"workspace_root": str(self.repo),
                                         "target_directory": str(self.root / "target"),
                                         "workspace_members": ["alpha", "beta"], "packages": packages}),
            "TMPDIR": str(self.root / "tmp"), "XDG_STATE_HOME": str(self.root / "state"),
            "XDG_CACHE_HOME": str(self.root / "cache"), "XDG_RUNTIME_DIR": str(self.root / "runtime"),
            "CARGO_HOME": str(self.root / "cargo-home"), "CARGO_TARGET_DIR": str(self.root / "target"),
            "VERIFY_STEPS_DIR": str(self.root / "verify-steps"),
            "BUILDLOG_DIR": str(self.root / "buildlog"), "BUILDLOG_OFF": "1", "BUILDLOG_SCOPE": "0",
            **memory_environment,
            "BUILD_HOLD_DIR": str(self.root / "build-hold"),
            "LINT_CONFIG_READER": str(SCRIPTS / "lint/lint_config.sh"),
            "LINT_SKIP_SWEEP": "1",
            **config_environment(self.root),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        })
        private = private_copy_config(self.root)
        copy_settings = private.settings.read_text().splitlines(keepends=True)
        for key, value in (("locks.probe_wait_seconds", "0.25"), ("locks.probe_retry_seconds", "1")):
            line, _ = conf.editable_line(private.settings, key)
            copy_settings[line] = f"{key}={value}\n"
        _ = private.settings.write_text("".join(copy_settings))
        configuration = Path(self.environment["CONF_DIR"])
        _ = write_config_fixture(configuration / "copies.conf", "git_timeout_seconds=600\n")
        _ = shutil.copy2(private.settings, configuration / "build_folders.conf")
        self.environment.update({key: value for key, value in private.environment.items() if key != "CONF_DIR"})
        with mock.patch.dict(os.environ, self.environment, clear=True):
            self.assertTrue(copies.gates_root().is_relative_to(self.root))
        # These tests use the interpreter cache. Exercise
        # the real shim's cache hit instead of revalidating Python every call.
        seed_interpreter_cache(self.root / "cache")
        _ = self.git("init", "-q", "-b", "test")
        _ = self.git("remote", "add", "origin", "https://example.invalid/workspace.git")
        _ = self.git("add", "-A")
        _ = self.git("-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
                     "commit", "-q", "-m", "base")

    def executable(self, path: Path, source: str) -> None:
        _ = path.write_text(source if source.startswith("#!") else f"#!{sys.executable}\n{source}", encoding="utf-8")
        path.chmod(0o755)

    def git(self, *arguments: str) -> str:
        return subprocess.run(["git", "-C", str(self.repo), *arguments], env=self.environment,
                              capture_output=True, text=True, check=True, timeout=TEST_HANG_GUARD_SECS).stdout.strip()

    def verify(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        arguments, pin = machine_pin(arguments)
        return subprocess.run(["bash", str(self.verify_script), "doc", *arguments], cwd=self.repo,
                              env={**self.environment, **pin}, capture_output=True, text=True, check=False,
                              timeout=TEST_HANG_GUARD_SECS)

    def pass_records(self) -> list[Path]:
        return list(self.records.rglob("*.json")) if self.records.exists() else []

    def cargo_calls(self) -> list[CargoDocCall]:
        return [cast(CargoDocCall, json.loads(line))
                for line in self.events.read_text(encoding="utf-8").splitlines()]

    def enable_held_mac_doc(self) -> None:
        holders = Path(self.environment["BUILD_HOLD_DIR"])
        holders.mkdir()
        _ = (holders / "other").write_text("private hold")
        settings = self.root / "mac.conf"
        _ = write_config_fixture(settings, f"linux_only.{self.repo.name}=\n", template="mac_test")
        _ = write_config_fixture(self.root / "build_targets.conf",
            "targets=natedev,mac\nkind.natedev=local\nplatform.natedev=linux\n"
            + "kind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac.conf\nlanes.mac.workspace=1\n"
            + UNREACHABLE_WAIT_FIXTURE)
        self.environment["MAC_TEST_CONFIG"] = str(settings)
        self.environment["CONF_DIR"] = str(Path(settings).parent)
        self.environment["MAC_IDLE_STATE_DIR"] = str(self.root / "mac-idle")
        self.environment["MAC_TEST_STATE_DIR"] = str(self.root / "mac-state")
        admission = caller_admission(self, self.root, self.environment)
        controls = caller_provider_controls(self, admission)
        controls.set_host("mac", placement.AllowedHost())
        self.environment["TEST_REAL_RECORD"] = str(SCRIPTS / "buildlog/record.py")
        from scripts.direct.verify_mac_offload_test_support import ASSIGNED_RUNNER_SETUP

        runner = self.root / "mac-doc.py"
        self.executable(runner, '''
import os
from pathlib import Path
import sys
import time
words = sys.argv[1:]
arguments = words
root = Path(os.environ["TEST_ORIGINAL_REPO"]).parent
result = Path(words[words.index("--result") + 1])
''' + ASSIGNED_RUNNER_SETUP + '''
assert words[words.index("--verb") + 1] == "doc"
assert words[words.index("--repo-root") + 1] == os.environ["TEST_ORIGINAL_REPO"]
os.chdir(words[words.index("--source-root") + 1])
result = "failed" if int(os.environ.get("TEST_DOC_STATUS", "0")) else "passed"
Path(words[words.index("--result") + 1]).write_text("mac=" + result + "\\nseconds=0\\n")
''' + CARGO_STUB.replace('arguments = sys.argv[1:]', 'arguments = ["doc", *words[words.index("--") + 1:]]').replace(
    '    raise SystemExit(int(os.environ.get("TEST_DOC_STATUS", "0")))',
    '''    if "--assignment-file" in words:
        fixture_outcome = placement.AttemptCompleted(int(os.environ.get("TEST_DOC_STATUS", "0")))
        fixture_evidence = execution_identity.ExecutionEvidenceUnavailable("the private doc command ended", time.time())
        fixture_cleanup_confirmed = True
    raise SystemExit(int(os.environ.get("TEST_DOC_STATUS", "0")))'''))
        self.environment["VERIFY_MAC_RUNNER"] = str(runner)


class PrivateVerifyDocFixture(VerifyDocFixture):
    """Run Verify from the private home that each case restores from the class seed."""

    @override
    def build_fixture(self) -> None:
        super().build_fixture()
        self.environment["IN_NIX_SHELL"] = "pure"
        install_verify_answers(self.root / "home")

    @override
    def setUp(self) -> None:
        super().setUp()
        self.verify_script: Path = self.root / "home/.claude/scripts/direct/verify.sh"
