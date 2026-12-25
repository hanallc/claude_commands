"""Prove the manual removal boundary in the platform sandbox."""

from __future__ import annotations

import hashlib
import os
from dataclasses import replace
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from scripts.lib import build_folders, conf, removal_guard
from scripts.lib.build_copies_test_support import write_private_build_roots
from scripts.lib.conf_reads import CONF_READ_LOG, CONF_SHIFT_READ_LOG
from scripts.lib.removal_bwrap_test_support import LINUX_CHECKOUT, BuildMount, RemovalSandbox
from scripts.lint import sweep
from scripts.lint.memory_test_support import config_environment, write_config_fixture
from scripts.mac_test import floor_claims

CANARY = "keep this content\n"
BUILD = "scripts/lint/sweep.py"
PATH_TAIL = r"""[^\s'"<>()\[\]{},;:]*"""
PROBE_OUTSIDE = """
import errno
from pathlib import Path
import sys

if sys.platform == "darwin":
    try:
        Path(sys.argv[1]).read_bytes()
    except OSError as error:
        assert error.errno in (errno.EPERM, errno.EACCES), error
    else:
        raise AssertionError("the sandbox allowed a read outside the fixture")

try:
    Path(sys.argv[1]).unlink()
except OSError as error:
    if sys.platform == "darwin":
        assert error.errno in (errno.EPERM, errno.EACCES), error
    else:
        assert error.errno in (errno.ENOENT, errno.EROFS, errno.EPERM, errno.EACCES), error
else:
    raise AssertionError("the sandbox allowed removal outside the fixture")
"""
PROBE_MOUNT = """
from pathlib import Path
import sys

mounts = Path("/proc/self/mountinfo").read_text().splitlines()
assert any(line.split()[4] == sys.argv[1] for line in mounts), sys.argv[1]
"""
CLEANUP = "scripts/disks/cleanup_old_folders.py"
PARENT_CLEANUP_WITH_PROCESS_FIXTURE = """
import json
from pathlib import Path
import subprocess
import sys

checkout, proc, *arguments = sys.argv[1:]
sys.path.insert(0, checkout)
from scripts.disks import cleanup_old_folders as cleanup

def fake_ssh(args):
    assert args[:4] == ("ssh", "-o", "BatchMode=yes", "mac"), args
    assert args[-1].splitlines()[1].endswith(" --json"), args
    assert (Path.home() / "rust/hanadocs/payload").read_text() == "keep this content\\n"
    mac = cleanup.HostList(cleanup.Machine.MAC, ()).record()
    return subprocess.CompletedProcess(args, 0, json.dumps(mac) + "\\n\\nrc=0\\n", "")

cleanup.PROC_ROOT = proc
raise SystemExit(cleanup.run_cli(arguments, run_ssh=fake_ssh))
"""


RETIRED_BUILD_PROOF = r"""
import shlex
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys

checkout = Path(sys.argv[1])
sys.path.insert(0, str(checkout))
from scripts.lib import build_copies, removal_approval, removal_guard
from scripts.lib.git_test_support import commit_repository
from scripts.lib.removal_bwrap_test_support import inventory
from scripts.lint import sweep
from scripts.production import retired_units

home = Path.home()
root = Path("/build/proof")
source = home / "rust/proof"
staff = home / "staff.json"
data = json.loads(staff.read_text())
data["rows"][0]["duties"] = ["kept-branches"]
data["rows"][1]["duties"] = ["build-folder-sweep-alerts"]
unit = data["rows"][-1]
data["rows"].append(dict(unit, id="s00000000021", name="exited",
                         exited=dict(since="2026-01-01T00:00:00+00:00", by="operator", why="test")))
data["rows"].append(dict(unit, id="s00000000022", name="reused"))
staff.write_text(json.dumps(data))
records = retired_units.record_folder()
records.mkdir(parents=True)
paths = {}
for index, name in enumerate(("gone", "busy", "ahead", "reused", "claimed", "unknown", "linted")):
    identity = f"s{index:011d}"
    paths[name] = records / (identity + ".json")
    paths[name].write_text(json.dumps(dict(staff_id=identity, name=name, former_names=[], retired_ns=1)))
for name in ("unit", "exited", "reused"):
    (home / "worktrees/proof" / name / "work").mkdir(parents=True)
for name in ("unit", "exited", "reused", "gone", "busy", "claimed"):
    output = root / name / "work/debug"
    output.mkdir(parents=True)
    (output / "file").write_text(name)
(root / "gone/empty").mkdir()
(root / "linted/work/package/verify-lint-copy").mkdir(parents=True)
(root / "gone/prodnames.lock").touch()
(root / "unknown").mkdir()
(root / "unknown/save").write_text("keep")
(root / "unknown/Cargo.lock").write_text("version = 4")
(root / "unknown/late.lock").touch()
(root / "unknown/changed.lock").touch()
(root / "unknown/work").mkdir()
private = home / "worktrees/proof/unknown"
private.mkdir()
private.chmod(0)
(source / "file").write_text("main")
commit = commit_repository(source, "Create the source")
subprocess.run(["git", "-C", source, "update-ref", "refs/remotes/origin/main", commit], check=True)
for name in ("gone", "ahead"):
    with build_copies.take_copy(source, commit, showrunner="proof", unit=name, work="test", purpose="test",
                                selection=build_copies.ExactCopyRequest(1)) as copy:
        if name == "ahead":
            (copy.path / "file").write_text("private")
            first = commit_repository(copy.path, "Keep this commit")
            (copy.path / "file").write_text("second")
            tip = commit_repository(copy.path, "Keep the second commit")
for number in (1, 2):
    with build_copies.take_copy(source, commit, showrunner="proof", unit="linted", work="test", purpose="test",
                                selection=build_copies.ExactCopyRequest(number)):
        pass
# Git status shows no empty folder.
copied = "target/package/verify-lint-copy"
(root / "linted/1" / copied).mkdir(parents=True)

def git(*args):
    return subprocess.check_output(["git", "-C", source, *args], text=True).strip()

ref = "refs/rescue/discarded/ahead-1/" + tip[:12]
inbox = home / "inbox"
(home / "receive.py").write_text('''import sys
from pathlib import Path
with Path.home().joinpath("inbox").open("a") as inbox:
    print(sys.argv[sys.argv.index("--text") + 1], file=inbox)
''')

kind = removal_approval.RemovalKind.RETIRED_UNIT_BUILD
approval = home / removal_approval.SANDBOX_APPROVALS / (kind.value + ".json")
saved = approval.read_bytes()
command = [sys.executable, str(checkout / "scripts/lint/sweep.py")]
claim = '''
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from scripts.lint import sweep
sweep.session_send.SEND_SCRIPT = Path.home() / "receive.py"
def claim(event, args):
    if event == "os.remove" and args[0] == "prodnames.lock":
        assert "STAFF_OPERATION_FD" not in os.environ
    late = Path("/build/proof/unknown/late.keep")
    # The first publication of the list comes after the judgment and before the first removal.
    if event == "os.rename" and Path(args[1]).suffix == ".jsonl" and not late.exists():
        late.touch()
        Path("/build/proof/unknown/changed.lock").write_text("private data")
        Path("/build/proof/linted/2/target/package/verify-lint-copy").mkdir(parents=True)
        staff = Path.home() / "staff.json"
        data = json.loads(staff.read_text())
        data["rows"].append(dict(data["rows"][-1], name="claimed", id="s00000000023"))
        staff.write_text(json.dumps(data))
sys.addaudithook(claim)
sys.exit(sweep.main(["--unused-folders"]))
'''

def run(*args, take=False):
    cmd = [sys.executable, "-c", claim, str(checkout)] if take else command + list(args)
    result = subprocess.run(cmd, cwd=home, capture_output=True, text=True, timeout=45)
    text = result.stdout + result.stderr
    assert not result.returncode, text
    return text

os.chdir(root / "busy/work")
before = inventory(root)
original = staff.read_bytes()
staff.write_text("{")
text = run("--unused-folders")
assert "cannot check staff" in text and inventory(root) == before, text
staff.write_bytes(original)
text = run("--unused-folders", "--dry-run")
assert str(root / "gone/1") in text and inventory(root) == before, text
assert "2 commits in " + ref in text and not git("for-each-ref", "refs/rescue"), text
text = run("--unused-folders")
assert "proof record is missing" in text and inventory(root) == before, text
approval.unlink()
with (root / "ahead/1.lock").open() as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    text = run("--unused-folders")
    assert "a lease lock is active" in text and "notice failed" not in text, text
lists = []
for mode in ("report", "report", "report", "remove"):
    config = home / "config/build_folders.conf"
    config.write_text(config.read_text().replace("removal.mode=remove", "removal.mode=" + mode)
                      .replace("removal.mode=report", "removal.mode=" + mode))
    if mode == "remove":
        run("prove", kind.value, *lists)
    text = run("--unused-folders")
    assert "report only" in text and inventory(root) == before, text
    assert "2 commits in " + ref in text and not git("for-each-ref", "refs/rescue"), text
    assert not list(sweep.rescue_directory().glob("*.json"))
    listing = Path(next(line.split(": ", 1)[1] for line in text.splitlines() if line.startswith("removal list: ")))
    lists.append(str(listing))
    rows = [removal_guard.ListedEntry.parse(line) for line in listing.read_text().splitlines()]
    assert {r.path for r in rows} == {root / p for p in (
        "ahead", "ahead/1", "gone", "gone/work", "gone/empty", "gone/1", "gone/prodnames", "claimed", "claimed/work", "linted/2", "unknown/late",
        "unknown/changed")}, (text, rows)
    assert all(sweep.row_kind(row) is kind for row in rows)
approval.write_bytes(saved)
text = run(take=True)
assert "no longer free" in text, text
assert "Cargo.lock is not a build folder lock" in text, text
assert (root / "unknown/Cargo.lock").read_text() == "version = 4"
assert (root / "unknown/changed.lock").read_text() == "private data"
assert "keep file" in text and (root / "unknown/late.lock").read_bytes() == b"", text
assert "worktree is present" in text and (root / "unknown/work").is_dir(), text
for name, copy in (("work", "package/verify-lint-copy"), ("1", copied), ("2", copied)):
    assert f"kept '{root / 'linted' / name}': the folder holds a lint copy" in text, text
    assert (root / "linted" / name / copy).is_dir(), text
assert sorted(p.name for p in root.iterdir()) == ["busy", "claimed", "exited", "linted", "reused", "unit", "unknown"], text
assert set(records.iterdir()) == set(paths.values()) - {paths["ahead"], paths["gone"]}, text
assert git("rev-parse", ref) == tip and git("rev-parse", ref + "^") == first
assert git("show", ref + ":file") == "second" and git("show", ref + "^:file") == "private"
message = inbox.read_text()
assert first + " Keep this commit" in message and tip + " Keep the second commit" in message, message
branch = next(line for line in message.splitlines() if line.startswith("git -C "))
subprocess.run(shlex.split(branch), check=True)
assert git("rev-parse", "refs/heads/ahead-1") == tip
(home / "worktrees/proof/claimed/work").mkdir(parents=True)
after = inventory(root)
text = run("--unused-folders")
assert inventory(root) == after, text
os.chdir(home)
text = run("--unused-folders", "--repo", str(source))
assert inventory(root) == {p: v for p, v in after.items() if p.parts[0] != "busy"}, text
assert set(records.iterdir()) == set(paths.values()) - {paths["ahead"], paths["gone"]}, text
text = run("--unused-folders")
assert set(records.iterdir()) == set(paths.values()) - {paths["ahead"], paths["gone"], paths["busy"]}, text
private.chmod(0o700)
"""


SAVED_COMMIT_PROOF = r"""
import json
from pathlib import Path
import shlex
import subprocess
import sys

checkout = Path(sys.argv[1])
sys.path.insert(0, str(checkout))
from scripts.lib import build_copies
from scripts.lib.git_test_support import commit_repository
from scripts.lint import sweep
from scripts.production import retired_units

home = Path.home()
root = Path("/build/proof")
source = home / "rust/proof"
staff = home / "staff.json"
data = json.loads(staff.read_text())
producer, showrunner = data["rows"][0], data["rows"][1]
showrunner["duties"] = ["build-folder-sweep-alerts"]
other = dict(id="s00000000031", parent=None, kind="producer", name="other", duties=["kept-branches"])
data["rows"].append(other)
staff.write_text(json.dumps(data))
with (home / "config/producer_map.conf").open("a") as rows:
    print(f"{showrunner['id']} = {producer['id']}", file=rows)
records = retired_units.record_folder()
records.mkdir(parents=True)
(source / "file").write_text("main")
commit = commit_repository(source, "Create the source")
subprocess.run(["git", "-C", source, "update-ref", "refs/remotes/origin/main", commit], check=True)
tips = {}
for index, name in enumerate(("one", "two", "lone", "clean")):
    identity = f"s{index:011d}"
    record = dict(staff_id=identity, name=name, former_names=[], retired_ns=1)
    if name in ("one", "two"):
        record["parent"] = showrunner["id"]
    (records / (identity + ".json")).write_text(json.dumps(record))
    with build_copies.take_copy(source, commit, showrunner="proof", unit=name, work="test", purpose="test",
                                selection=build_copies.ExactCopyRequest(1)) as copy:
        if name != "clean":
            (copy.path / "file").write_text(name)
            tips[name] = commit_repository(copy.path, "Work of " + name)

(home / "receive.py").write_text('''import json, sys
from pathlib import Path
to, text = (sys.argv[sys.argv.index(name) + 1] for name in ("--to", "--text"))
present = sorted(path.parent.name for path in Path("/build/proof").glob("*/1"))
with Path.home().joinpath("inbox").open("a") as inbox:
    print(json.dumps([to, text, present]), file=inbox)
failing = Path.home() / "failing"
sys.exit(3 if failing.exists() and failing.read_text() == to else 0)
''')
program = '''
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from scripts.lint import sweep
sweep.session_send.SEND_SCRIPT = Path.home() / "receive.py"
sys.exit(sweep.main(["--unused-folders", *sys.argv[2:]]))
'''

def run(*args):
    result = subprocess.run([sys.executable, "-c", program, str(checkout), *args], cwd=home, capture_output=True,
                            text=True, timeout=45)
    text = result.stdout + result.stderr
    assert not result.returncode, text
    inbox = home / "inbox"
    messages = [json.loads(line) for line in inbox.read_text().splitlines()] if inbox.exists() else []
    inbox.unlink(missing_ok=True)
    return text, messages

def copies():
    return sorted(path.parent.name for path in root.glob("*/1"))

def refs():
    return subprocess.check_output(["git", "-C", source, "for-each-ref", "refs/rescue"], text=True)

every = ["clean", "lone", "one", "two"]
text, messages = run("--dry-run")
assert not messages and not refs() and copies() == every, (text, messages)

mapped, fallback = "staff:" + producer["id"], "staff:" + other["id"]
(home / "failing").write_text(mapped)
text, messages = run()
assert sorted(to for to, _, _ in messages) == sorted((mapped, fallback)), (text, messages)
assert all(present == every for _, _, present in messages), messages
assert copies() == ["one", "two"], text
for name in ("one", "two"):
    assert f"kept '{root / name / '1'}': the message about its commit {tips[name]} failed" in text, text
    assert tips[name] in refs()
alone, = (sent for to, sent, _ in messages if to == fallback)
assert tips["lone"] + " Work of lone" in alone and "Work of one" not in alone, alone

(home / "failing").unlink()
text, messages = run()
(to, sent, present), = messages
assert to == mapped and present == ["one", "two"], messages
for name in ("one", "two"):
    ref = f"refs/rescue/discarded/{name}-1/{tips[name][:12]}"
    assert f"{root / name / '1'} (unit {name})\n{tips[name]} Work of {name}\nSaved in {source} as {ref}." in sent, sent
    subprocess.run(shlex.split(next(line for line in sent.splitlines() if line.endswith(ref))), check=True)
    branch = subprocess.check_output(["git", "-C", source, "rev-parse", f"refs/heads/{name}-1"], text=True)
    assert branch.strip() == tips[name], branch
assert not copies() and not list(sweep.rescue_directory().glob("*.json")), text
text, messages = run()
assert not messages, messages
print(sent)
"""


class RemovalProofTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "requires a Linux bind mount")
    def test_mirror_removal_checks_the_mount_for_each_root_spelling(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="mirror-mount-proof-"))).resolve()
        home = base / "home"
        nested = home / "build" / "mounted"
        approved = home / "mirrors"
        nested.mkdir(parents=True)
        approved.mkdir()
        (home / "alias").symlink_to(nested, target_is_directory=True)
        environment = config_environment(base)
        config = Path(environment["CONF_DIR"])
        write_private_build_roots(config / "build_folders.conf", home, conf.local_host_key_name())
        bwrap = shutil.which("bwrap")
        self.assertIsNotNone(bwrap)
        assert bwrap is not None
        checkout = Path(__file__).resolve().parents[2]
        program = """
from pathlib import Path
import sys
from unittest.mock import patch

from scripts.copies import copies, remote_copy_records
from scripts.copies.copies_test_support import mirror_arguments
from scripts.lib import build_folders
from scripts.mac_test import floor_claims

root, action = sys.argv[1:]
tree = Path(root) / "repository"
mirror = remote_copy_records.RemoteMirror("alpha", copies.SelectedRepository("repository"), "host", str(tree), "holder")
if action == "refuse":
    for operation in ("mirror-receive", "mirror-remove"):
        args = mirror_arguments(mirror, operation)
        try:
            if operation == "mirror-receive":
                copies.receive_metadata(tree, args)
            else:
                copies.mirror_remove(args)
        except build_folders.RemovalTreeChanged as error:
            assert "crosses a mount" in str(error), error
        else:
            raise AssertionError(f"{operation} accepted {tree}")
        assert not tree.exists(), tree
else:
    copies.receive_metadata(tree, mirror_arguments(mirror, "mirror-receive"))
    payload = tree / "payload"
    payload.touch()
    with patch.object(floor_claims, "read_claims", return_value=floor_claims.ClaimSnapshot(frozenset())):
        assert copies.mirror_remove(mirror_arguments(mirror, "mirror-remove")) == 0
    assert not tree.exists(), tree
"""
        command = [bwrap, "--unshare-all", "--die-with-parent", "--ro-bind", "/", "/",
                   "--dev", "/dev", "--proc", "/proc", "--bind", str(base), str(base),
                   "--bind", str(nested), str(nested), "--bind", str(approved), str(approved)]
        for name in (CONF_READ_LOG, CONF_SHIFT_READ_LOG):
            if log := os.environ.get(name):
                folder = str((checkout / log).parent)
                command.extend(["--bind", folder, folder])
        for spelling, setting, action in ((nested, "~/alias", "refuse"), (home / "alias", "~/alias", "refuse"),
                                          (approved, "~/mirrors", "remove")):
            with self.subTest(spelling=spelling):
                _ = write_config_fixture(config / "mac_test.conf", f"mirror_root={setting}\n")
                result = subprocess.run([*command, "--", sys.executable, "-B", "-c", program, str(spelling), action],
                                        cwd=checkout, env={**os.environ, **environment, "HOME": str(home),
                                                           "PYTHONPATH": str(checkout),
                                                           "CLAUDE_DISABLE_DATACLASS_CODE_CACHE": "1"},
                                        text=True, capture_output=True, check=False, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(sys.platform == "linux", "requires a Linux bind mount")
    def test_mirror_remove_refuses_a_same_inode_mount_after_opening_the_parent(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="mirror-remount-proof-"))).resolve()
        home = base / "home"
        root = home / "mirrors"
        (root / "ordinary").mkdir(parents=True)
        environment = config_environment(base)
        config = Path(environment["CONF_DIR"])
        write_private_build_roots(config / "build_folders.conf", home, conf.local_host_key_name())
        _ = write_config_fixture(config / "mac_test.conf", "mirror_root=~/mirrors\n")
        unshare = shutil.which("unshare")
        assert unshare is not None
        checkout = Path(__file__).resolve().parents[2]
        program = """
from contextlib import contextmanager
import ctypes
import os
from pathlib import Path
from unittest.mock import patch

from scripts.copies import copies, remote_copy_records
from scripts.copies.copies_test_support import mirror_arguments
from scripts.lib import build_folders, removal_guard
from scripts.mac_test import floor_claims

tree = Path.home() / "mirrors/ordinary/repository"
mirror = remote_copy_records.RemoteMirror("alpha", copies.SelectedRepository("repository"), "host", str(tree), "holder")
copies.receive_metadata(tree, mirror_arguments(mirror, "mirror-receive"))
payload = tree / "payload"
payload.write_text("keep")
authority = floor_claims.removal_authority_path(tree)
saved = (tree / floor_claims.MIRROR_RECORD).read_bytes()
authority.write_bytes(saved)
first_open = copies.mirror_removal_parent

@contextmanager
def mount_after_open(path):
    with first_open(path) as parent:
        mount = ctypes.CDLL(None, use_errno=True).mount
        name = os.fsencode(parent.path)
        bind = 4096
        if mount(name, name, None, ctypes.c_ulong(bind), None) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), parent.path)
        new = os.open(parent.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            assert os.path.samestat(os.fstat(new), os.fstat(parent.directory))
            assert removal_guard.mount_id(new) != parent.mount
        finally:
            os.close(new)
        yield parent

with (patch.object(copies, "mirror_removal_parent", mount_after_open),
      patch.object(floor_claims, "read_claims", return_value=floor_claims.ClaimSnapshot(frozenset()))):
    try:
        copies.mirror_remove(mirror_arguments(mirror, "mirror-remove"))
    except build_folders.RemovalTreeChanged as error:
        assert "mirror parent changed" in str(error), error
    else:
        raise AssertionError("mirror-remove accepted a new mount with the same inode")
assert payload.read_text() == "keep"
assert authority.read_bytes() == saved
"""
        command = [unshare, "--user", "--map-root-user", "--mount", "--propagation", "private",
                   "--pid", "--fork", "--mount-proc"]
        result = subprocess.run([*command, "--", sys.executable, "-B", "-c", program], cwd=checkout,
                                env={**os.environ, **environment, "HOME": str(home), "PYTHONPATH": str(checkout),
                                     "CLAUDE_DISABLE_DATACLASS_CODE_CACHE": "1"},
                                text=True, capture_output=True, check=False, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(sys.platform == "linux", "requires bubblewrap")
    def test_mac_cull_can_write_only_to_approved_output_on_the_mirror_mount(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="mac-cull-proof-"))).resolve()
        home = base / "home"
        mirror = home / "mirrors"
        mirror.mkdir(parents=True)
        environment = config_environment(base)
        write_private_build_roots(Path(environment["CONF_DIR"]) / "build_folders.conf", home, conf.local_host_key_name())
        _ = write_config_fixture(Path(environment["CONF_DIR"]) / "mac_test.conf",
                                 "mirror_root=~/mirrors\n# range: 5e-324..\nmac_budget_gib.recent=0.0001\n")
        program = """
import errno
from pathlib import Path
from unittest.mock import patch

from scripts.lib import conf
from scripts.lint import sweep
from scripts.mac_test import floor_claims

home = Path.home()
mirror = home / "mirrors"
keep = home / "rust" / "sample" / "source.rs"
try:
    keep.unlink()
except OSError as error:
    assert error.errno == errno.EROFS, error
else:
    raise AssertionError("the source tree is writable")

settings = sweep.MacCullSettings(conf.read("mac_test"), 48 * 3600)
claims = floor_claims.ClaimSnapshot(frozenset({"claimed"}))
leased = frozenset(path for path in mirror.iterdir() if path.name != "leased")
policy = sweep.MacFloor((str(mirror),), claims, mirror, frozenset({mirror / "leased"}), leased)
with (patch.object(sweep, "free_bytes", return_value=0),
      patch.object(sweep, "mac_outputs_in_use", return_value=False),
      patch.object(floor_claims, "read_claims", return_value=claims)):
    result = sweep.cull_mac_floor(policy, settings, 1, 0, str(home), False, lint_settings=conf.read("lint"))
assert result.status == 0, result
assert result.removed > 0, result
"""
        checkout = Path(__file__).resolve().parents[2]
        bwrap = shutil.which("bwrap")
        self.assertIsNotNone(bwrap)
        assert bwrap is not None
        source = home / "rust" / "sample"
        source.mkdir(parents=True)
        _ = (source / "source.rs").write_text(CANARY)
        _ = (source / ".git").write_text(CANARY)
        mounted = mirror / "mounted/target/debug/deps/mount"
        mounted.mkdir(parents=True)

        def unit_file(repo: str, name: str, value: str, age: int) -> Path:
            workspace = mirror / repo
            tree = workspace / "target/debug"
            fingerprint = tree / ".fingerprint" / f"{name}-{value}"
            fingerprint.mkdir(parents=True)
            payload = tree / "deps" / f"{name}-{value}"
            payload.parent.mkdir(exist_ok=True)
            _ = payload.write_bytes(os.urandom(64 * 1024))
            _ = (workspace / floor_claims.MIRROR_MARK).write_text("registered remote mirror")
            _ = (tree.parent / ".rustc_info.json").write_text("{}")
            used = time.time() - age * 86_400
            os.utime(payload, (used, used))
            return payload

        recent = unit_file("recent", "recent", "0123456789abcdef", 0)
        old_unit = unit_file("recent", "old-unit", "1111111111111111", 3)
        idle = unit_file("idle", "idle", "0123456789abcdef", 3)
        claimed = unit_file("claimed", "claimed", "0123456789abcdef", 3)
        leased = unit_file("leased", "leased", "0123456789abcdef", 3)
        bound = unit_file("mounted", "mounted", "0123456789abcdef", 3)
        mirror_git = mirror / "recent/.git/HEAD"
        mirror_git.parent.mkdir()
        head = "ref: refs/heads/main\n"
        _ = mirror_git.write_text(head)
        linked = mirror / "linked"
        linked.mkdir()
        _ = (linked / floor_claims.MIRROR_MARK).write_text("registered remote mirror")
        (linked / "target").symlink_to(source)
        outside_target = mirror / "keep.txt"
        _ = outside_target.write_text(CANARY)
        idle_target = mirror / "idle/target"
        nested_link = idle_target / "debug/nested-link"
        nested_link.symlink_to(outside_target)
        old_time = time.time() - 3 * 86_400
        for path in (idle_target, *idle_target.rglob("*")):
            os.utime(path, (old_time, old_time), follow_symlinks=False)
        command = [bwrap, "--unshare-all", "--die-with-parent", "--ro-bind", "/", "/", "--dev", "/dev"]
        for name in (CONF_READ_LOG, CONF_SHIFT_READ_LOG):
            log = os.environ.get(name)
            if log:
                log_folder = str((checkout / log).parent)
                command.extend(["--bind", log_folder, log_folder])
        # The cull also writes its publication locks in the fixture state.
        state = Path(environment["CONF_DIR"]) / build_folders.FIXTURE_PUBLICATION_DIR
        state.mkdir(mode=0o700, exist_ok=True)
        # Restore the fixture when the private /dev hides a fixture under /dev/shm.
        command.extend(["--proc", "/proc", "--ro-bind", str(base), str(base), "--bind", str(mirror), str(mirror),
                        "--bind", str(state), str(state),
                        "--ro-bind", str(source), str(mounted), "--", sys.executable, "-B", "-c", program])
        result = subprocess.run(command, cwd=checkout, env={
            **os.environ, **environment, "HOME": str(home), "PYTHONPATH": str(checkout),
            "CLAUDE_DISABLE_DATACLASS_CODE_CACHE": "1",
        }, text=True, capture_output=True, check=False, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(old_unit.exists(), result.stdout + result.stderr)
        self.assertFalse(idle_target.exists())
        self.assertFalse(os.path.lexists(nested_link))
        self.assertEqual(outside_target.read_text(), CANARY)
        self.assertTrue((linked / "target").is_symlink())
        for path in (recent, claimed, leased, bound):
            self.assertTrue(path.is_file(), path)
        for path in (source / "source.rs", source / ".git"):
            self.assertEqual(path.read_text(), CANARY)
        self.assertEqual(mirror_git.read_text(), head)
        self.assertFalse(idle.exists())

    def sandbox(self) -> RemovalSandbox:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="removal-proof-"))).resolve()
        sandbox = RemovalSandbox(parent / "fixture")
        sandbox.configure()
        outside = sandbox.outside.read_bytes()
        result = sandbox.python("-c", PROBE_OUTSIDE, str(sandbox.outside))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(sandbox.outside.read_bytes(), outside)
        return sandbox

    def canary(self, sandbox: RemovalSandbox, path: Path) -> Path:
        local = sandbox.host_path(path)
        local.parent.mkdir(parents=True, exist_ok=True)
        _ = local.write_text(CANARY)
        return path

    def assert_canaries(self, sandbox: RemovalSandbox, paths: tuple[Path, ...]) -> None:
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(sandbox.host_path(path).read_text(), CANARY)

    def tool(self, sandbox: RemovalSandbox, script: str, *args: str,
             status: int = 0) -> subprocess.CompletedProcess[str]:
        result = sandbox.script(script, *args)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, status, output)
        paths = re.compile(rf"(?<![\w/])(?:{re.escape(str(sandbox.fixture))}|/(?!/)){PATH_TAIL}")
        for match in paths.finditer(output):
            path = Path(match[0])
            self.assertTrue(sandbox.contains(path), f"{path} is outside the fixture:\n{output}")
        return result

    def read_plan(self, sandbox: RemovalSandbox, result: subprocess.CompletedProcess[str],
                  expected: Path) -> tuple[Path, bytes, removal_guard.ListedEntry]:
        plans = [Path(line.removeprefix("removal list: ")) for line in result.stdout.splitlines()
                 if line.startswith("removal list: ")]
        self.assertEqual(len(plans), 1, result.stdout + result.stderr)
        plan = plans[0]
        self.assertEqual(plan.parent, sandbox.home / removal_guard.LIST_DIRECTORY)
        data = sandbox.host_path(plan).read_bytes()
        rows = [removal_guard.ListedEntry.parse(line) for line in data.decode().splitlines()]
        self.assertEqual([row.path for row in rows], [expected])
        [row] = rows
        for path in (row.path, row.anchor):
            self.assertTrue(sandbox.contains(path), f"{path} is outside the fixture")
        if isinstance(row.evidence, Path):
            self.assertTrue(sandbox.contains(row.evidence), f"{row.evidence} is outside the fixture")
        return plan, data, row

    def remove(self, sandbox: RemovalSandbox, plan: Path, digest: str, *,
               status: int = 0) -> subprocess.CompletedProcess[str]:
        return self.tool(sandbox, "scripts/lib/removal_guard.py", "remove", "--list", str(plan),
                         "--sha256", digest, status=status)

    def prove(self, sandbox: RemovalSandbox, script: str, args: tuple[str, ...], *,
              manual: tuple[Path, ...] = ()) -> None:
        candidate = sandbox.build / "proof/unit/short"
        keep = tuple(self.canary(sandbox, path) for path in (
            sandbox.build / "session/keep", sandbox.build / "claude/scratch/keep",
            sandbox.home / "top-level", sandbox.home / "rust/keep", sandbox.home / "worktrees/keep",
            sandbox.home / ".claude/keep", sandbox.home / "nixos/keep",
        ))
        payload = self.canary(sandbox, candidate / "output")
        preview = self.tool(sandbox, script, *args, "--dry-run")
        self.assertNotIn("removal list:", preview.stdout)
        self.assertFalse(sandbox.host_path(sandbox.home / removal_guard.LIST_DIRECTORY).exists())
        self.assert_canaries(sandbox, (*keep, payload))

        plan, approved, row = self.read_plan(sandbox, self.tool(sandbox, script, *args),
                                              manual[0] if manual else candidate)
        if manual:
            [entry] = manual
            self.assertEqual(row.fingerprint, "")
            refused = self.remove(sandbox, plan, hashlib.sha256(approved).hexdigest())
            self.assertIn(f"kept {str(entry)!r}", refused.stdout)
            self.assertEqual(sandbox.host_path(entry / "keep").read_text(), CANARY)
            plan, approved, row = self.read_plan(
                sandbox, self.tool(sandbox, BUILD, "--target-dir", str(candidate)), candidate)

        self.assert_canaries(sandbox, (*keep, payload))
        self.assertEqual(row.anchor, candidate)
        self.assertTrue(row.fingerprint)
        self.assertIs(row.evidence, removal_guard.UnknownMaker.NO_EVIDENCE)
        digest = hashlib.sha256(approved).hexdigest()
        edited = plan.with_name("edited.jsonl")
        # One forbidden folder is in /build and one is under ~/rust, outside /build.
        for forbidden in (keep[0].parent, keep[3].parent):
            stamp = removal_guard.fingerprint(sandbox.host_path(forbidden))
            changed = replace(row, path=forbidden, anchor=forbidden, fingerprint=stamp).line() + "\n"
            _ = sandbox.host_path(edited).write_text(changed)
            invalid = self.remove(sandbox, edited, digest, status=1)
            self.assertIn("SHA-256 does not match", invalid.stderr)
            refused = self.remove(sandbox, edited, hashlib.sha256(changed.encode()).hexdigest())
            self.assertEqual(refused.stdout.splitlines(), [
                f"kept {str(forbidden)!r}: {removal_guard.RefusalReason.OUTSIDE_ROOT.value}",
            ])
            self.assert_canaries(sandbox, (*keep, payload))
        removed = self.remove(sandbox, plan, digest)
        self.assertIn(f"removed {str(candidate)!r}", removed.stdout)
        self.assertFalse(sandbox.host_path(candidate).exists())
        self.assert_canaries(sandbox, keep)

    def test_temporary_sweep_lists_for_manual_review(self) -> None:
        sandbox = self.sandbox()
        candidate = sandbox.temporary / "verify-hold.999999.abcdefgh"
        payload = self.canary(sandbox, candidate / "keep")
        old = 1_700_000_000
        for path in (payload, candidate):
            os.utime(sandbox.host_path(path), (old, old))
        self.prove(sandbox, "scripts/lint/tmp_sweep.py", (), manual=(candidate,))

    @unittest.skipUnless(sys.platform == "linux", "requires Bubblewrap")
    def test_retired_build_sweep_requires_free_names_and_approval(self) -> None:
        sandbox = self.sandbox()
        result = sandbox.python("-c", RETIRED_BUILD_PROOF, str(LINUX_CHECKOUT))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(sys.platform == "linux", "requires Bubblewrap")
    def test_retired_build_sweep_tells_each_producer_before_it_removes_a_folder(self) -> None:
        sandbox = self.sandbox()
        sandbox.write_proof(sweep.RETIRED_BUILD_RULE.record)
        result = sandbox.python("-c", SAVED_COMMIT_PROOF, str(LINUX_CHECKOUT))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_build_sweep_removes_only_the_reviewed_build_form(self) -> None:
        sandbox = self.sandbox()
        self.prove(sandbox, BUILD, ("--target-dir", str(sandbox.build / "proof/unit/short")))

    def test_cleanup_removes_only_the_approved_exact_folder(self) -> None:
        sandbox = self.sandbox()
        candidate = sandbox.home / "old-output"
        payload = self.canary(sandbox, candidate / "payload")
        bare = sandbox.home / "old-archive" / "saved.git"
        model = sandbox.build / "proof" / "unit" / "short"
        worktree = sandbox.home / "old-worktree"
        hanadocs = sandbox.home / "rust" / "hanadocs"
        keep = tuple(self.canary(sandbox, path) for path in (
            sandbox.home / "old-output-next/payload", hanadocs / "payload", model / "payload", worktree / ".git",
            bare / "HEAD", bare / "objects" / "object", bare / "refs" / "head",
        ))
        paths = ", ".join(map(str, (candidate, hanadocs, model, model.parent.parent, worktree, bare.parent)))
        _ = sandbox.host_path(sandbox.home / "config/disks.conf").write_text(
            f"[cleanup]\ncleanup.dead.natedev={paths}\ncleanup.dead.mac={paths}\n"
            + f"cleanup.list_only.natedev={sandbox.build / 'sccache'}\ncleanup.list_only.mac=~/build/kept\n"
            + "cleanup.list_only_reason.natedev=shared tool cache\ncleanup.list_only_reason.mac=kept by hand\n")

        proc = sandbox.home / "proc"
        if sys.platform == "linux":
            sandbox.host_path(proc / "self").mkdir(parents=True)
            _ = sandbox.host_path(proc / "self/status").write_text("CapPrm: 0000000000000000\n")
            cli = sandbox.script(CLEANUP, "--host-list")
            self.assertEqual(cli.returncode, 0, cli.stdout + cli.stderr)
            self.assertIn(f"{str(candidate)!r}", cli.stdout)

        def run_parent(*arguments: str) -> subprocess.CompletedProcess[str]:
            return sandbox.python("-c", PARENT_CLEANUP_WITH_PROCESS_FIXTURE, str(LINUX_CHECKOUT),
                                  str(proc), *arguments)

        if sys.platform == "linux":
            pid = proc / "42"
            sandbox.host_path(pid / "fd").mkdir(parents=True)
            _ = sandbox.host_path(pid / "status").write_text(
                f"Uid: {os.geteuid()} {os.geteuid()}\nState: S\nThreads: 1\n")
            _ = sandbox.host_path(pid / "environ").write_bytes(b"")
            sandbox.host_path(pid / "cwd").symlink_to(candidate)
            _ = sandbox.host_path(pid / "comm").write_text("cargo\n")
            busy = run_parent()
            self.assertEqual(busy.returncode, 0, busy.stdout + busy.stderr)
            self.assertIn(f"{str(candidate)!r}", busy.stdout)
            self.assertIn("stays: the program cargo (pid 42) works in this folder", busy.stdout)
            self.assertNotIn("would remove", busy.stdout)
            self.assertEqual(busy.stdout.splitlines()[0], "No folders would be removed.")
            shutil.rmtree(sandbox.host_path(pid))

        def run_cleanup(*arguments: str) -> subprocess.CompletedProcess[str]:
            if sys.platform == "linux":
                return run_parent("--host-list", *arguments)
            return sandbox.script(CLEANUP, "--host-list", *arguments)

        preview = run_cleanup()
        self.assertEqual(preview.returncode, 0, preview.stdout + preview.stderr)
        self.assertIn(f"{str(candidate)!r}", preview.stdout)
        self.assertEqual(preview.stdout.count("\twould remove:"), 1, preview.stdout)
        for git_work in (worktree, bare.parent):
            with self.subTest(folder=git_work):
                self.assertRegex(preview.stdout, rf"{str(git_work)!r}\t<?[0-9]+\.[0-9]{{2}} MiB\tstays: "
                                 + "holds Git work; the owner saves it first")
                self.assertNotIn("the owner saves it, then removes the folder by hand", preview.stdout)
        self.assertIn(f"{model.parent.parent.as_posix()!r}\tunknown\tstays: contains a model folder", preview.stdout)
        self.assert_canaries(sandbox, (payload, *keep))
        command = preview.stdout.splitlines()[-1]
        self.assertRegex(command, r" --go [0-9a-f]{64}$")
        approval = command.rsplit(" --go ", 1)[-1]
        refused = run_cleanup("--go", "0" * 64)
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("list digest changed", refused.stderr)
        self.assert_canaries(sandbox, (payload, *keep))
        removed = run_cleanup("--go", approval)
        self.assertEqual(removed.returncode, 0, removed.stdout + removed.stderr)
        self.assertEqual(removed.stdout.splitlines(), [f"removed {str(candidate)!r}"])
        self.assertFalse(sandbox.host_path(candidate).exists())
        self.assert_canaries(sandbox, keep)

    @unittest.skipUnless(sys.platform == "linux", "requires a Linux bind mount")
    def test_absent_scratch_recovery_refuses_a_bind_mounted_parent(self) -> None:
        sandbox = self.sandbox()
        source = sandbox.build / "proof/unit/absent"
        sandbox.host_path(source.parent).mkdir(parents=True)
        sandbox.bind_source.mkdir()
        mounted = replace(sandbox, mount=BuildMount.BIND_UNIT)
        program = """
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[2])
from scripts.lib import build_folders, scratch

source = Path(sys.argv[1])
task = scratch.removal_mark(source)
cargo = scratch.cargo_removal_mark(source)
scratch.atomic_record(task, {"task": "gate:absent"})
scratch.atomic_record(cargo, [])
try:
    scratch.finish_removal(source)
except build_folders.RemovalTreeChanged as error:
    assert "crosses a mount" in str(error), error
else:
    raise AssertionError("scratch finished removal across a mount")
assert task.is_file() and cargo.is_file()
"""
        result = mounted.python("-c", program, str(source), str(LINUX_CHECKOUT))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(sys.platform == "linux", "requires a Linux bind mount")
    def test_removal_refuses_a_bind_mount_above_the_reviewed_folder(self) -> None:
        sandbox = self.sandbox()
        candidate = sandbox.build / "proof/unit/short"
        payload = self.canary(sandbox, candidate / "output")
        plan, data, row = self.read_plan(sandbox, self.tool(sandbox, BUILD, "--target-dir", str(candidate)), candidate)
        self.assertTrue(row.fingerprint)

        outside = sandbox.bind_source / "short" / "output"
        outside.parent.mkdir(parents=True)
        _ = outside.write_text(CANARY)
        mounted = replace(sandbox, mount=BuildMount.BIND_UNIT)
        probe = mounted.python("-c", PROBE_MOUNT, str(candidate.parent))
        self.assertEqual(probe.returncode, 0, probe.stdout + probe.stderr)
        result = self.remove(mounted, plan, hashlib.sha256(data).hexdigest())
        self.assertIn(f"kept {str(candidate)!r}: {candidate.parent}: the removal crosses a mount", result.stdout)
        self.assertEqual(outside.read_text(), CANARY)
        self.assert_canaries(sandbox, (payload,))

    def test_host_path_refuses_parent_steps_and_links_outside_the_fixture(self) -> None:
        sandbox = self.sandbox()
        with self.assertRaises(AssertionError):
            _ = sandbox.host_path(sandbox.home / ".." / "escape")
        outside = sandbox.outside if sys.platform == "darwin" else Path("/outside")
        with self.assertRaises(AssertionError):
            _ = sandbox.host_path(outside)
        link = sandbox.home / "link"
        sandbox.host_path(link).symlink_to(sandbox.outside)
        with self.assertRaises(AssertionError):
            _ = sandbox.host_path(link)
