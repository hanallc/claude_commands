"""Tests for the conversation file guard (List 922)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import cast, override
from unittest.mock import patch

from scripts.hooks import transcript_guard
from scripts.production import staff
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

HOOK = Path(__file__).resolve().parent / "pre-tool-use-transcript-guard.py"
ACCOUNTS = ("", *(str(number) for number in range(1, 8)))
PROJECT = "-home-fixture"


class TranscriptGuardTests(unittest.TestCase):
    home: Path = Path()
    projects: Path = Path()
    folder: Path = Path()
    conversation: Path = Path()
    memory: Path = Path()

    @override
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="transcript-guard-"))).resolve()
        self.projects = self.home / ".claude/projects"
        self.folder = self.projects / PROJECT
        (self.folder / "memory").mkdir(parents=True)
        (self.folder / "session/subagents").mkdir(parents=True)
        self.conversation = self.folder / "session.jsonl"
        _ = self.conversation.write_text("{}\n")
        _ = (self.folder / "session/subagents/agent.jsonl").write_text("{}\n")
        self.memory = self.folder / "memory/note.md"
        _ = self.memory.write_text("note\n")
        for account in ACCOUNTS[1:]:
            (self.home / f".claude{account}").mkdir()
            (self.home / f".claude{account}/projects").symlink_to(self.projects)
        _ = self.enterContext(patch.object(transcript_guard, "HOME", self.home))

    def refusal(self, tool: str, cwd: Path | None = None, **tool_input: str) -> str:
        payload = {"tool_name": tool, "tool_input": tool_input, "cwd": str(cwd or self.home)}
        return transcript_guard.refusal(json.dumps(payload))

    def bash(self, command: str, cwd: Path | None = None) -> str:
        return self.refusal("Bash", cwd, command=command)

    def test_file_tools_refuse_a_conversation_file_through_each_account_path(self) -> None:
        paths = [str(self.conversation), f"~/.claude/projects/{PROJECT}/session.jsonl",
                 f"~/.claude/projects/{PROJECT}/session/subagents/agent.jsonl"]
        paths += [str(self.home / f".claude{account}/projects/{PROJECT}/session.jsonl") for account in ACCOUNTS[1:]]
        for tool in ("Write", "Edit", "MultiEdit"):
            for path in paths:
                with self.subTest(tool=tool, path=path):
                    self.assertIn("conversation file", self.refusal(tool, file_path=path))

    def test_file_tools_allow_memory_and_other_files(self) -> None:
        for path in (str(self.memory), f"~/.claude3/projects/{PROJECT}/memory/new.md", str(self.home / "notes.jsonl")):
            with self.subTest(path=path):
                self.assertEqual(self.refusal("Write", file_path=path), "")

    def test_bash_refuses_each_change_to_a_conversation_file_or_its_folder(self) -> None:
        path = f"~/.claude/projects/{PROJECT}/session.jsonl"
        for command in (
            f"echo '{{}}' >> {path}",
            f"printf x > {self.home}/.claude5/projects/{PROJECT}/session.jsonl",
            f"echo x | tee -a {path}",
            f"mv {path} /tmp/moved.jsonl",
            f"mv {path} ~/.claude/projects/{PROJECT}/renamed.jsonl",
            f"rm -f {path}",
            f"truncate -s 0 {path}",
            f"mv ~/.claude/projects/{PROJECT} /tmp/moved-folder",
            f"mv ~/.claude7/projects/{PROJECT}/session /tmp/moved-session",
            f"rm -rf ~/.claude2/projects/{PROJECT}",
            f"cp /tmp/forged.jsonl ~/.claude/projects/{PROJECT}/",
            f"cp /tmp/forged ~/.claude/projects/{PROJECT}/session.jsonl",
            f"sed -i 's/a/b/' {path}",
            f"python3 -c \"open('{path}', 'a').write('x')\"",
            f"python3 - <<'EOF'\nfrom pathlib import Path\nPath('{path}').write_text('x')\nEOF",
            f"sh -c 'rm {path}'",
            f"find ~/.claude/projects -name '*.jsonl' -delete",
            f"dd if=/dev/null of={path}",
            "rm -rf ~/.claude",
            f"rm -rf {self.home}/.claude/",
        ):
            with self.subTest(command=command):
                self.assertNotEqual(self.bash(command), "")

    def test_python_refuses_a_write_whose_target_is_a_conversation_file(self) -> None:
        path = f"~/.claude/projects/{PROJECT}/session.jsonl"
        for code in (
            f"p = Path('{path}')\np.write_text('x')",
            f"with open('{path}', 'w') as f:\n    f.write('x')",
            f"import os\nos.remove('{path}')",
            f"import shutil\nshutil.copy('/tmp/forged', '{path}')",
            f"import shutil\nshutil.rmtree('~/.claude/projects/{PROJECT}')",
            f"p = '{path}'\nopen(p, 'w').write('x') (",
            f"def f(p):\n    open(p, 'w').write('x')\nf('{path}')",
            f"for p in ['{path}']:\n    Path(p).unlink()",
            f"a, b = '{path}', 1\nopen(a, 'w').write('x')",
            f"m = input()\nopen('{path}', m).write('x')",
            f"import shutil\nshutil.copy('/tmp/x', dst='{path}')",
            f"import os\nos.rename(src='/tmp/x', dst='{path}')",
            f"Path.write_text(Path('{path}'), 'x')",
            f"from os import unlink\nunlink('{path}')",
            f"import shutil\nshutil.rmtree('~/.claude/projects/{PROJECT}/memory/..')",
            f"import os\nos.chdir('~/.claude/projects/{PROJECT}')\nopen('session.jsonl', 'a').write('x')",
            f"import shutil\nshutil.unpack_archive('/tmp/a.zip', '~/.claude/projects/{PROJECT}')",
        ):
            with self.subTest(code=code):
                self.assertNotEqual(self.bash(f"python3 - <<'PY'\n{code}\nPY"), "")
        for command in (f"python3 -W ignore -c \"open('{path}', 'a').write('x')\"",
                        f"python3 -X dev -c \"open('{path}', 'a').write('x')\"",
                        f"python3 /dev/stdin <<'PY'\nopen('{path}', 'a').write('x')\nPY",
                        f"cd ~/.claude/projects/{PROJECT} && python3 -c \"open('session.jsonl', 'a').write('x')\"",
                        f"cd \"$W\" && py - <<'PY'\nPath('out.txt').write_text('{path}')\nPY",
                        f"cd ~/.claude/projects/{PROJECT} && echo x >> session.jsonl"):
            with self.subTest(command=command):
                self.assertNotEqual(self.bash(command), "")

    def test_python_allows_a_write_to_another_file_whose_text_names_a_projects_path(self) -> None:
        path = f"~/.claude/projects/{PROJECT}/session.jsonl"
        for code in (
            f"from pathlib import Path\nPath('/tmp/state.json').write_text('read {path}')",
            f"s = 'home / \".claude4/projects/builds\" / name'\nPath('test_x.py').write_text(s)",
            f"open('/tmp/out.txt', 'w').write(open('{path}').read())",
            f"import shutil\nshutil.copy('{path}', '/tmp/copy.jsonl')",
            f"Path('~/.claude/projects/{PROJECT}/memory/note.md').write_text('x')",
            f"p = Path('test_x.py')\np.write_text(p.read_text().replace('a', 'home / \".claude/projects\"'))",
        ):
            with self.subTest(code=code):
                self.assertEqual(self.bash(f"python3 - <<'PY'\n{code}\nPY"), "")
        self.assertEqual(self.bash(f"python3 -c \"open('/tmp/x', 'w').write('{path}')\""), "")
        self.assertEqual(self.bash(f"py - <<'PY'\nPath('t.py').write_text('{path}')\nPY\npy -m unittest t"), "")
        self.assertEqual(self.bash(f"cd /tmp/worktree && py - <<'PY'\nPath('out.txt').write_text('{path}')\nPY"), "")
        for command in ('cd "$W" && echo x >> log.jsonl', 'cd "$W" && rm old.jsonl', 'cd "$W" && jq . a.json > out.jsonl'):
            with self.subTest(command=command):
                self.assertEqual(self.bash(command), "")
        self.assertNotEqual(self.bash(f"printf \"open('{path}', 'w')\" | python3 -"), "")

    def test_bash_refuses_a_relative_path_inside_a_projects_folder(self) -> None:
        self.assertNotEqual(self.bash("echo x >> session.jsonl", cwd=self.folder), "")
        self.assertNotEqual(self.bash("mv session.jsonl old.jsonl", cwd=self.folder), "")

    def test_bash_refuses_a_write_through_a_link_to_the_projects_folder(self) -> None:
        link = self.home / "alias"
        link.symlink_to(self.projects)
        self.assertNotEqual(self.bash(f"echo x >> {link}/{PROJECT}/session.jsonl"), "")

    def test_bash_allows_reads_and_memory_writes(self) -> None:
        path = f"~/.claude/projects/{PROJECT}/session.jsonl"
        for command in (
            f"cat {path}",
            f"grep -c type {path} | head -3",
            f"python3 -c \"print(open('{path}').read())\"",
            f"python3 -c \"print(len(open('{path}').readlines()))\" > /tmp/count.txt",
            f"cp {path} /tmp/copy.jsonl",
            f"echo x > ~/.claude/projects/{PROJECT}/memory/note.md",
            f"rm ~/.claude/projects/{PROJECT}/memory/note.md",
            f"mv /tmp/note.md ~/.claude/projects/{PROJECT}/memory/",
            "echo x > /tmp/other.jsonl",
            "ls ~/.claude/projects",
            "rm -rf ~/.claude1/scratch",
            "rm ~/.claude/scripts/old.py",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.bash(command), "")

    def test_a_quoted_greater_than_sign_is_no_redirection(self) -> None:
        path = f"~/.claude/projects/{PROJECT}/session.jsonl"
        search = ("import sys,json\nfor l in open(sys.argv[1]):\n    o=json.loads(l)\n"
                  + "    if o.get(\"timestamp\",\"\")>\"2026-12-24T06:02\" and len(l)<9000: print(l[:3800])")
        for command in (
            f"python3 -c '{search}' '{self.conversation}'",
            f"env -C /tmp ~/.claude/scripts/lib/py -I -c '{search}' {path}",
            f"env -C /tmp -u NAME KEY=1 python3 -c '{search}' {path}",
            f"python3 -c 'import json,sys\n[print(json.loads(l)) for l in open(sys.argv[1]) if len(l)>5]' {path}",
            f"python3 -c 'import sys; print(1>0, open(sys.argv[1], \"r\", encoding=\"utf-8\", errors=\"replace\").read())' {path}",
            f"grep -o 'check.py --map[^|>]*' {path} | sort",
            f"jq 'select(.size > 5)' {path}",
            f"rg a\\>b {path}",
            f"python3 -c '{search}' {path} > /tmp/found.txt",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.bash(command), "")

    def test_a_redirection_in_quoted_code_or_after_a_quoted_word_stays_refused(self) -> None:
        path = f"~/.claude/projects/{PROJECT}/session.jsonl"
        for command in (
            f"bash -c 'echo x > {path}'",
            f"sh -c 'echo x >> {path}'",
            f"zsh -lc \"echo x > {path}\"",
            f"bash -c 'cat > \"$0\"' {path}",
            f"timeout 5 bash -c 'cat > \"$0\"' {path}",
            f"eval 'echo x >' {path}",
            f"ssh host 'cat >' {path}",
            f"fish -c 'cat >' {path}",
            f"php -r 'system(\"cat > \" . $argv[1]);' {path}",
            f"lua -e 'os.execute(\"cat > \" .. arg[1])' {path}",
            f"nix-shell --run 'cat >' {path}",
            f"program-in-no-list 'cat >' {path}",
            f"env -C /tmp program-in-no-list 'cat >' {path}",
            f"env -C grep program-in-no-list 'cat >' {path}",
            f"xargs grep 'a>b' {path}",
            f"rg --pre 'cat >' {path}",
            f"python3 tool.py 'cat >' {path}",
            f"python3 tool.py -c 'cat >' {path}",
            f"python3 -m tool -c 'cat >' {path}",
            f"env -C /tmp python3 -c 'import sys; open(sys.argv[1], \"w\").write(\"a>b\")' {path}",
            f"python3 -c 'import os,sys; getattr(os, \"sys\" + \"tem\")(\"cat > \" + sys.argv[1])' {path}",
            f"awk '{{print > ARGV[1]}}' {path}",
            f"perl -e 'open(F, \">$ARGV[0]\")' {path}",
            f"python3 -c 'import os,sys; os.system(\"cat > \" + sys.argv[1])' {path}",
            f"python3 -c 'import sys; open(sys.argv[1], \"w\").write(\"a>b\")' {path}",
            f"python3 -c 'print(1 > 0)' > {path}",
            f"python3 -c 'print(1 > 0)' 2>> {path}",
            f"echo x &> {path}",
            f"echo \"$(echo x > {path})\"",
        ):
            with self.subTest(command=command):
                self.assertNotEqual(self.bash(command), "")

    def test_python_code_with_a_quoted_greater_than_sign_that_can_write_stays_refused(self) -> None:
        path = f"~/.claude/projects/{PROJECT}/session.jsonl"
        for code in (
            'import sys; print("a>b", file=open(str(sys.argv[1]),"w"))',
            "import os,sys; os.open(sys.argv[1], os.O_WRONLY|os.O_TRUNC); 1>0",
            'import io,sys; io.FileIO(sys.argv[1],"w"); 1>0',
            'import sys; m="w"; open(sys.argv[1],m); 1>0',
            'import sys; open(sys.argv[1], mode="r+"); 1>0',
            'import sys; o=open; o(sys.argv[1], "w"); 1>0',
            'import sys; open(*[sys.argv[1], "w"]); 1>0',
            'import sys; open(sys.argv[1], **{"mode": "w"}); 1>0',
            'import json,sys; json.codecs.open(sys.argv[1], "w"); 1>0',
            'import sys; sys.modules["os"].truncate(sys.argv[1], 0); 1>0',
            "import fileinput,sys; fileinput.input(sys.argv[1], inplace=True); 1>0",
            "import sqlite3,sys; sqlite3.connect(sys.argv[1]); 1>0",
            'import logging,sys; logging.basicConfig(filename=sys.argv[1]); logging.error("a>b")',
            'import os,sys; os.link("/tmp/x", sys.argv[1]); 1>0',
            'import os,sys; os.posix_spawn("/bin/tee", ["tee", sys.argv[1]], {}); 1>0',
            'import asyncio,sys; asyncio.create_subprocess_shell("cat > " + sys.argv[1])',
            'import asyncio,sys; asyncio.create_subprocess_exec("tee", sys.argv[1]); 1>0',
            "import sys; print(1>0",
        ):
            for start in ("", "env -C /tmp "):
                with self.subTest(code=code, start=start):
                    self.assertNotEqual(self.bash(f"{start}python3 -c '{code}' {path}"), "")
        self.assertNotEqual(self.bash(f'python3 -c "$CODE; 1>0" {path}'), "")

    def test_python_code_that_only_reads_can_hold_run_and_write_words_as_data(self) -> None:
        path = f"~/.claude/projects/{PROJECT}/session.jsonl"
        start = "import json,sys; f=sys.argv[1]; "
        # The guard refused each of these when it searched the full code text.
        for code in (
            start + '[print(l) for l in open(f) if json.loads(l)["timestamp"]>"2026-12-24"]',
            start + '[print(l) for l in open(f) if json.loads(l)["type"]=="system" and len(l)>5]',
            start + '[print(l) for l in open(f) if len(l)>5 and "empty" not in l]',
            start + '[print(l) for l in open(f) if len(l)>5 and "executed" in l]',
            start + '[print(f"system {len(l)>5} {l}") for l in open(f)]',
            start + '[print(l) for l in open(f) if len(l)>5 and ".write(" in l]',
            'import re,sys; r=re.compile("subprocess|exec"); [print(l) for l in open(sys.argv[1]) if len(l)>5 and r.search(l)]',
            start + 'from collections import Counter; c=Counter(json.loads(l)["type"] for l in open(f)); '
            + 'print([k for k,n in c.most_common(9) if n>5 and k!="system"])',
            start + 'from datetime import datetime,timezone; t=datetime(2026,12,24,tzinfo=timezone.utc); '
            + '[print(l) for l in open(f) if datetime.fromisoformat(json.loads(l)["timestamp"])>t and "system" in l]',
            'import re,sys; [print(m.group(1)) for l in open(sys.argv[1]) if len(l)>5 and (m:=re.search("(system|user)", l))]',
            start + 'print(sorted((l for l in open(f) if len(l)>5), key=lambda l: json.loads(l).get("system", ""))[:3])',
            start + 'path=obj=tool=enum={}; [path.setdefault(i, l) for i,l in enumerate(open(f)) for _ in l if len(l)>5]; '
            + 'print("system", path, file=sys.stderr)',
        ):
            with self.subTest(code=code):
                self.assertEqual(self.bash(f"python3 -c '{code}' {path}"), "")

    def test_python_code_that_names_a_run_or_a_write_or_reaches_one_by_text_stays_refused(self) -> None:
        path = f"~/.claude/projects/{PROJECT}/session.jsonl"
        run = '"import os; os.system(\'\"\'\"\'cat > x\'\"\'\"\')"'
        for code in (
            # A name of RUN_CALL as an attribute, an import alias, a class pattern, a keyword, a parameter and a function.
            f"import sys; sys.stdin.exec({run})",
            "from json import loads as system; system(1>0)",
            f"import json\nmatch json:\n    case object(exec=run): run({run})",
            "dict(system=1>0)",
            "(lambda spawn: spawn)(1>0)",
            "def popen(): pass\npopen(); 1>0",
            # A write method on an object that is not from open(), called directly or through a second name.
            'import sys; type(sys.stdout.buffer.raw)(sys.argv[1], "w").write("a>b")',
            'import sys; w=type(sys.stdout.buffer.raw)(sys.argv[1], "w").write; w("system>")',
            'import sys; sys.argv[1].unlink(); 1>0',
            # A name that reaches the interpreter by text.
            f'import sys; sys._getframe().f_builtins["exec"]({run})',
            f'import sys\ntry: 1/0\nexcept Exception: sys.exc_info()[2].tb_frame.f_builtins["exec"]({run})',
            f'(i for i in "a").gi_frame.f_globals["system"]({run})',
            f'(i for i in "a").gi_frame.f_locals["system"]({run})',
            f'(lambda g: type(lambda: 0)(g.gi_code.replace(co_names=("system",)), {{}})({run}))(i for i in "a")',
            'import sys; sys.meta_path[2].find_spec("subprocess").loader.load_module().run("cat > x", shell=True)',
            'import sys; sys.path_hooks[1]("/x").find_spec("subprocess").loader.load_module().run("cat > x", shell=True)',
            'import sys; list(sys.path_importer_cache.values())[0].find_spec("subprocess").loader.load_module().run("cat > x")',
            'import sys\nmatch sys:\n    case object(modules=m): m["subprocess"].run("cat > x", shell=True)',
            f'match len:\n    case object(__self__=b): b.x["exec"]({run})',
            f'type(lambda: 0)(compile({run}, "", "exec"), {{}})()',
            'import re; list(re.enum.Enum._convert_("W", "posix", lambda n: n=="system"))[0].value("cat > x")',
            'import re; re.functools.update_wrapper(print, re, assigned=("system",)); 1>0',
            'import json; json.codecs.lookup("system"); 1>0',
            'import re; re.copyreg.constructor("system"); 1>0',
            'import collections,sys; got=[]; sys.setprofile(lambda f,e,a: got.append(a)); collections.namedtuple("A","b"); '
            + f"got[0]({run})",
            f"import sys; sys.settrace(lambda f,e,a: a({run}))",
            f"import sys; sys.addaudithook(lambda e,a: a[0]({run}))",
            f"import sys; sys.monitoring.register_callback(1, 2, lambda *a: a[2]({run}))",
            f"breakpoint(commands=[{run}])",
            'import sys; type(sys.stdout.buffer.raw)(sys.argv[1], "w"); "system>"',
            'import sys; type(sys.stdout.buffer.detach())(sys.argv[1], "w"); "system>"',
            'import sys; sys.path.insert(0, "/tmp/system"); import datetime; 1>0',
            'import sys as s; s.path.insert(0, "/tmp/system"); import datetime; 1>0',
            'from sys import path; path.insert(0, "/tmp/system"); import datetime; 1>0',
            'from sys import path as p; p.insert(0, "/tmp/system"); import datetime; 1>0',
            'from sys import *; path.insert(0, "/tmp/system"); import datetime; 1>0',
            'import sys; setattr(sys, "path", ["/tmp/system"]); import datetime; 1>0',
            'import sys; from json import tool; sys.argv=["t", "/tmp/system.json", sys.argv[1]]; tool.main(); 1>0',
            'import sys; from json import tool; tool.argparse.FileType("w")(sys.argv[1]); "system>"',
            'import sys; from json import tool as t; t.argparse.FileType("w")(sys.argv[1]); "system>"',
            'import sys; w=type(sys.stdout)(type(sys.stdout.buffer)(sys.argv[1], "w")); print("<a>", file=w)',
            f'try: "{{0.__self__.exec.zz}}".format(len)\nexcept AttributeError as e: e.obj({run}); 1>0',
            'import sys\ntry: "{0.raw.zz}".format(sys.stdout.buffer)\n'
            + 'except AttributeError as e: type(e.obj)(sys.argv[1], "w"); "system>"',
            f'B=type("B", (type,), {{"__match_args__": ("exec",)}})\nmatch len:\n    case B(e): e({run})',
            'import sys\nclass M(type):\n    def __instancecheck__(c, o): return True\n'
            + 'P=M("P", (), {"__match_args__": ("path",)})\n'
            + 'match sys:\n    case P(m): m.insert(0, "/tmp/system")\nimport datetime; 1>0',
            'help("system"); 1>0',
            # A function defined after this import finds the names of sys as built-ins.
            'import datetime, sys as __builtins__\ndef g(): path.insert(0, "/tmp/system")\ng(); 1>0',
            # A write method of any object, and open as a value.
            'import sys; sys.stdout.write("a>b")',
            'import sys; w=sys.argv[1].unlink; w(); 1>0',
            'import sys; list(map(open, sys.argv[1:], ["w"])); "system>"',
            'from collections import defaultdict; defaultdict(open)["system"]; 1>0',
            # Code that is too deep for the parser.
            'import sys; open(sys.argv[1], "w").write(' + "+".join(['"a>b"'] * 20_000) + ")",
            'x="system>"; x=' + "-" * 6_000 + "1",
        ):
            with self.subTest(code=code[:200]):
                self.assertNotEqual(self.bash(f"python3 -c '{code}' {path}"), "")

    def test_codex_patch_refuses_each_change_to_a_conversation_file(self) -> None:
        path = f"~/.claude/projects/{PROJECT}/session.jsonl"
        for header in ("Add File", "Update File", "Delete File"):
            with self.subTest(header=header):
                patch = f"*** Begin Patch\n*** {header}: {path}\n+x\n*** End Patch\n"
                self.assertIn("conversation file", self.refusal("apply_patch", command=patch))
        moved = f"*** Begin Patch\n*** Update File: /tmp/a.jsonl\n*** Move to: {path}\n*** End Patch\n"
        self.assertNotEqual(self.refusal("apply_patch", command=moved), "")
        self.assertNotEqual(self.refusal("apply_patch", self.folder, command="*** Add File: session.jsonl\n+x\n"), "")

    def test_codex_patch_allows_memory_and_other_files(self) -> None:
        for path in (str(self.memory), str(self.home / "notes.jsonl")):
            with self.subTest(path=path):
                self.assertEqual(self.refusal("apply_patch", command=f"*** Update File: {path}\n+x\n"), "")

    def test_codex_shell_word_list_and_workdir_are_read(self) -> None:
        payload = {"tool_name": "Bash", "cwd": str(self.home),
                   "tool_input": {"command": ["bash", "-lc", "rm session.jsonl"], "workdir": str(self.folder)}}
        self.assertNotEqual(transcript_guard.refusal(json.dumps(payload)), "")

    def test_other_tools_and_unreadable_payloads_pass(self) -> None:
        self.assertEqual(self.refusal("Read", file_path=str(self.conversation)), "")
        self.assertEqual(transcript_guard.refusal("not json"), "")

    def test_hook_prints_a_deny_decision(self) -> None:
        stdout, _ = self.run_hook("Write", "on", file_path=str(self.conversation), content="x")
        output = cast(dict[str, dict[str, str]], json.loads(stdout))
        self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")

    def memory_refusal(self, kind: str | None, tool: str, **tool_input: str) -> transcript_guard.MemoryRefusal | None:
        """The memory refusal for a session whose staff row has this kind (None: no staff row)."""
        payload = {"tool_name": tool, "tool_input": tool_input, "cwd": str(self.home), "session_id": "fixture-session"}
        row = None if kind is None else SimpleNamespace(kind=kind)
        with patch.object(staff, "local_by_current_session", return_value=row) as lookup:
            reason = transcript_guard.memory_refusal(json.dumps(payload))
        lookup.assert_called_once_with("fixture-session")
        return reason

    def test_a_unit_director_a_worker_or_a_showrunner_cannot_write_a_memory_file(self) -> None:
        memory = f"~/.claude3/projects/{PROJECT}/memory"
        calls: tuple[tuple[str, dict[str, str]], ...] = (
            ("Write", {"file_path": str(self.memory)}),
            ("Edit", {"file_path": f"{memory}/new.md"}),
            ("Bash", {"command": f"echo note >> {memory}/note.md"}),
            ("Bash", {"command": f"cp /tmp/note.md {memory}/"}),
            ("Bash", {"command": f"rm {memory}/note.md"}),
            ("Bash", {"command": f"python3 -c \"open('{self.memory}', 'w').write('x')\""}),
        )
        for kind in ("unit", "worker", "showrunner", "test_unit", "test_worker", "test_showrunner"):
            for tool, tool_input in calls:
                with self.subTest(kind=kind, tool=tool, tool_input=tool_input):
                    self.assertIsNotNone(self.memory_refusal(kind, tool, **tool_input))
        self.assertEqual(self.memory_refusal("unit", "Write", file_path=str(self.memory)),
                         transcript_guard.MemoryRefusal(f"Write on memory file {self.memory}", transcript_guard.UNIT_ADVICE))
        self.assertIsNone(self.memory_refusal("unit", "Bash", command=f"cat {memory}/note.md > /tmp/out.md"))

    def test_a_showrunner_refusal_sends_the_note_to_the_list_item_or_the_producer(self) -> None:
        refused = self.memory_refusal("showrunner", "Write", file_path=str(self.memory))
        self.assertEqual(refused, transcript_guard.MemoryRefusal(
            f"Write on memory file {self.memory}",
            "A showrunner does not write a memory file. Put the note in the List item, or send it to your producer."))

    def test_a_producer_or_a_session_with_no_staff_row_writes_a_memory_file(self) -> None:
        for kind in ("producer", "test_producer", None):
            for tool, tool_input in (("Write", {"file_path": str(self.memory)}),
                                     ("Bash", {"command": f"echo note >> {self.memory}"})):
                with self.subTest(kind=kind, tool=tool):
                    self.assertIsNone(self.memory_refusal(kind, tool, **tool_input))
        # A conversation file stays closed to all, and the conversation check runs without the memory rule.
        self.assertIn("conversation file", self.refusal("Write", file_path=str(self.conversation)))
        self.assertEqual(self.refusal("Write", file_path=str(self.memory)), "")

    def test_the_memory_check_reads_no_staff_row_for_a_call_that_names_no_memory_folder(self) -> None:
        with patch.object(staff, "local_by_current_session") as lookup:
            payload = {"tool_name": "Bash", "tool_input": {"command": "echo x > /tmp/out"}, "session_id": "fixture-session"}
            self.assertIsNone(transcript_guard.memory_refusal(json.dumps(payload)))
        lookup.assert_not_called()

    def run_hook(self, tool: str, switch: str | None, **tool_input: str) -> tuple[str, list[str]]:
        """Run the hook with this switch value (None: no config file) and return its output and the record lines."""
        config = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="transcript-guard-conf-")))
        if switch is not None:
            _ = (config / "transcript_guard.conf").write_text(f"# one of: on, off\nenabled={switch}\n")
        sessions = self.home / ".claude/sessions"
        sessions.mkdir(parents=True, exist_ok=True)
        _ = (sessions / "4242.json").write_text(json.dumps({"name": "fixture-session"}))
        payload = json.dumps({"tool_name": tool, "cwd": str(self.home), "tool_input": tool_input})
        result = subprocess.run([sys.executable, str(HOOK)], input=payload, capture_output=True, text=True,
                                env={**os.environ, "HOME": str(self.home), "CONF_DIR": str(config), "CLAUDE_PID": "4242"},
                                timeout=TEST_HANG_GUARD_SECS, check=False)
        # An unusable switch value prints the config warning and keeps the guard on.
        self.assertEqual((result.returncode, result.stderr == ""), (0, switch in ("on", "off")))
        record = self.home / transcript_guard.RECORD
        lines = record.read_text().splitlines() if record.exists() else []
        if record.exists():
            record.unlink()
        return result.stdout, lines

    def test_each_refusal_writes_one_record_line_with_no_file_content(self) -> None:
        output, lines = self.run_hook("Write", "on", file_path=str(self.conversation), content="SECRET-CONTENT")
        self.assertIn('"deny"', output)
        self.assertIn("send.py received NAME HH:MM", output)
        self.assertNotIn(" cp", output)
        self.assertEqual(len(lines), 1)
        time, session, tool, reason = lines[0].split("\t")
        self.assertRegex(time, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00$")
        self.assertEqual((session, tool), ("fixture-session", "Write"))
        self.assertEqual(reason, f"Write on conversation file {self.conversation}")
        self.assertNotIn("SECRET-CONTENT", lines[0])
        output, lines = self.run_hook("Bash", "on", command=f"head -3 {self.conversation} > {self.home}/copy.txt")
        self.assertEqual((output, lines), ("", []))

    def test_the_switch_off_lets_the_call_pass_and_an_unusable_value_keeps_the_guard_on(self) -> None:
        self.assertEqual(self.run_hook("Bash", "off", command=f"rm {self.conversation}"), ("", []))
        for switch in ("maybe", None):
            with self.subTest(switch=switch):
                output, lines = self.run_hook("Bash", switch, command=f"rm {self.conversation}")
                self.assertIn('"deny"', output)
                self.assertEqual(len(lines), 1)


if __name__ == "__main__":
    _ = unittest.main()
