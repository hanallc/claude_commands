"""Copy guard checks use real repository paths and executable planted scripts."""
from __future__ import annotations

import ast
from collections.abc import Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from typing import ClassVar, cast, override
from uuid import uuid4

from scripts.copies import copies, copy_guard, shell_syntax
from scripts.lib import build_folders_test_support, conf, conf_fixture
from scripts.lib.fork_test_support import forked_main
from scripts.production.cli_fixture import ImmutableGitSeed


@dataclass(frozen=True)
class ShellPolicyCase:
    command: str
    operation: str


def shell_policy_cases() -> tuple[ShellPolicyCase, ...]:
    """The same paired policy cases exercise both registered hook fronts."""
    return tuple(ShellPolicyCase(command, operation) for command, operation in (
        ("echo '$(date)'", ""),
        ("echo '$(git clone a b)'", ""),
        ('printf %s "$(date)"', ""),
        (r'echo "\$(git clone a b)"', ""),
        ("printf '%s\n' ';' git clone a b", ""),
        ("cat <<'DOC'\necho $(git clone a b)\nDOC", ""),
        ("bash -c 'git status'", ""),
        ('echo "$(cat <<< "$HOME")"', ""),
        ('printf %s "$((2 << 1))"', ""),
        ('echo "$(git clone a b)"', "git clone"),
        ('printf %s "$(git worktree add dst HEAD)"', "git worktree add"),
        ("true; git clone a b", "git clone"),
        ("cat <<DOC\n$(git clone a b)\nDOC", "git clone"),
        ("bash -c 'git clone a b'", "git clone"),
        (">output git clone a b", "git clone"),
        ('echo "$(printf %s "$(git clone a b)")"', "git clone"),
        ("cat <(git clone a b)", "git clone"),
        ("cat > >(git worktree add dst HEAD)", "git worktree add"),
        ("echo `git clone a b`", "git clone"),
        ("git -C clone status", ""),
        ("git -c alias.clone=show status", ""),
        ("git show clone", ""),
        ("git -C repo worktree add dst HEAD", "git worktree add"),
        ('copies.py run --repo "$(git clone a b)" --commit HEAD -- true', "git clone"),
        ('value=$(git clone a b)', "git clone"),
        ('cat >"$(git clone a b)"', "git clone"),
        ("bash <<'DOC'\ngit clone a b\nDOC", "git clone"),
        ("RUN=(git status); \"${RUN[@]}\"", ""),
        ("RUN=(\n# a reader's literal apostrophe\ngit status\n); \"${RUN[@]}\"", ""),
        ("echo \"$(cat <<'DOC'\ntext with ) and ' unmatched quote\nDOC\n)\"", ""),
        ("RUN=(git clone a b); \"${RUN[@]}\"", "git clone"),
        ("RUN=(git); RUN+=(clone a b); printf %s \"${RUN[@]}\"", ""),
        ("RUN=(git); RUN+=(clone a b); \"${RUN[@]}\"", "git clone"),
        ("$'git' clone a b", "git clone"),
        ("$'echo' '$(git clone a b)'", ""),
        ("cat <<DOC\n<(git clone a b)\nDOC", ""),
        ("cat <<'DOC'\n<(git clone a b)\nDOC", ""),
        ("cat <<DOC\n${missing:-<(git clone a b)}\nDOC", ""),
        ("bash -c 'cat' <<'DOC'\ngit clone a b\nDOC", ""),
        ("bash -O extglob -c 'git clone a b'", "git clone"),
        ("bash -O extglob -ec 'git worktree add dst HEAD'", "git worktree add"),
        ("bash -s <<< 'git clone a b'", "git clone"),
        ("bash -s <<< 'git status'", ""),
        ("bash -s 3<<'DOC' 0<<< 'git status'\ngit clone a b\nDOC", ""),
        ("bash -s 0<<< 'git clone a b' 0<<< 'git status'", ""),
        ("bash -s 0<<< 'git status' 0<<< 'git clone a b'", "git clone"),
        ("bash -s 3<<< 'git clone a b' 0<&3", "git clone"),
        ("bash -s 0<&3 3<<< 'git clone a b' 0<<< 'git status'", ""),
        ("bash -c 'cat' 3>\"$(git clone a b)\"", "git clone"),
        ("bash -- script.sh <<'DOC'\ngit clone a b\nDOC", ""),
        ("'git' clone a b", "git clone"),
        ('echo "$(case x in x) date;; esac)"', ""),
        ('echo "$(case x in x) git clone a b;; esac)"', "git clone"),
        (shlex.join(["python3", "-c", "import subprocess; subprocess.run(['git','clone','a','b'])"]), "git clone"),
        (shlex.join(["python3", "-IW", "error", "-c", "import subprocess; subprocess.run(['git','status'])"]), ""),
        *((shlex.join(["python3", "-c", program]), operation) for program, operation in python_block_cases()),
    ))


def python_block_cases() -> tuple[tuple[str, str], ...]:
    """Post-block bindings shared by scanner and both registered-front fixtures."""
    source = str(Path(__file__).resolve().parents[2])
    return (
        ('import subprocess\nwith open("input"):\n argv = ["git", "clone", "a", "b"]\nsubprocess.run(argv)', "git clone"),
        ('import subprocess\nif condition:\n argv = ["git", "status"]\nelse:\n argv = ["git", "clone", "a", "b"]\nsubprocess.run(argv)', "git clone"),
        ('import subprocess\nfor item in (1, 2):\n argv = ["git", "worktree", "add", "dst", "HEAD"]\nsubprocess.run(argv)', "git worktree add"),
        ('import subprocess\nwhile condition:\n argv = ["git", "clone", "a", "b"]\nsubprocess.run(argv)', "git clone"),
        ('import subprocess\ntry:\n argv = ["git", "status"]\nexcept Exception:\n argv = ["git", "clone", "a", "b"]\nsubprocess.run(argv)', "git clone"),
        ('import subprocess\ntry:\n pass\nexcept Exception:\n argv = ["git", "clone", "a", "b"]\nelse:\n argv = ["git", "status"]\nsubprocess.run(argv)', "git clone"),
        ('import subprocess\nsubprocess.run(["bash", "-s"], input="git clone a b", text=True)', "git clone"),
        (f'import shutil\nwith open("input"):\n source = {source!r}\nshutil.copytree(source, "dst")', "copytree of repository"),
        ('import subprocess\nargv = ["git", "status"]\nif condition:\n argv = ["git", "clone", "a", "b"]\nelse:\n subprocess.run(argv)', ""),
    )


def argv_policy_cases() -> tuple[tuple[list[str], str], ...]:
    return ((["bash", "-c", "git clone a b"], "git clone"),
            (["bash", "-O", "extglob", "-c", "git worktree add dst HEAD"], "git worktree add"),
            (["python3", "-c", "import subprocess; subprocess.run(['git', 'clone', 'a', 'b'])"], "git clone"),
            (["bash", "--", "script.sh"], ""))


def unresolved_policy_cases() -> tuple[tuple[str, str], ...]:
    return (("bash -s", "cannot resolve interpreter stdin"),
            ("bash -c", "missing interpreter command"),
            ("bash -s 3<<'DOC'\ngit status\nDOC", "cannot resolve interpreter stdin"))


@dataclass(frozen=True)
class RecordedPolicyCase:
    name: str
    provenance: str
    command: str | list[str]
    expected: str
    command_visits: tuple[tuple[str, ...], ...] = ()


def ordinary_agent_corpus() -> tuple[RecordedPolicyCase, ...]:
    """Check recorded tool commands against fixed copy-policy results.

    The commands use /workspace paths and each fixture's private working directory.
    The tests inspect the commands without execution.
    """
    return (
        RecordedPolicyCase("python-version-long", "closure3 F030 rejected combined front", "python3 --version", ""),
        RecordedPolicyCase("python-version-short", "closure3 F030 rejected combined front", "python3 -V", ""),
        RecordedPolicyCase("bash-version", "closure3 F030 rejected combined front", "bash --version", ""),
        RecordedPolicyCase("array-keyword", "closure3 F031 rejected combined front",
                           'words=(if); printf \'%s\\n\' "${words[@]}"', ""),
        RecordedPolicyCase("typecheck-vector", "copies-test round3 run 20261031T134606-2867258-e3d6 argv",
                           ["basedpyright", "--venvpath", "/workspace/style", "scripts/copies/copy_guard.py"], ""),
        RecordedPolicyCase("unittest-vector", "copies-test round3 run 20261031T134255-1332727-f031 argv",
                           ["env", "-u", "PYTHONPATH", "-u", "PYTHONUNBUFFERED", "-u", "REFUSAL_WATCH_INVENTORY",
                            "-u", "STAFF_OPERATION_FD", "python3", "-m", "unittest", "discover", "-s", "scripts/copies", "-p", "test_copy_guard.py"], ""),
        RecordedPolicyCase("source-read", "copies-test round4 source inspection Bash payload",
                           "sed -n '90,290p' scripts/copies/shell_syntax.py", ""),
        RecordedPolicyCase("literal-substitution", "round3 paired case via Claude and Codex fronts",
                           "echo '$(git clone a b)'", ""),
        RecordedPolicyCase("heredoc-text", "round3 paired case via Claude and Codex fronts",
                           "cat <<'DOC'\n<(git clone a b)\nDOC", ""),
        RecordedPolicyCase("clone-refused", "round3 paired case via Claude and Codex fronts",
                           'echo "$(git clone a b)"', "git clone"),
        RecordedPolicyCase("generated-program-unresolved", "round3 command; Spec item 1 permits expanded program text",
                           'bash -c "$(printf \'git status\')"', ""),
        RecordedPolicyCase("joined-expanded-python", "Phase 41t command review",
                           '''python3 -c "import os; os.system('git clone ' + '$(printf source)' + ' /tmp/x')"''',
                           "git clone"),
        RecordedPolicyCase("attached-expanded-command", "Phase 41t command review",
                           '''python3 -c"import subprocess;subprocess.run(['git','clone','source','$(printf destination)'])"''',
                           "git clone"),
        RecordedPolicyCase("expanded-python-syntax", "Phase 41t command review",
                           '''python3 -c "import subprocess;n=1${SUFFIX:-};subprocess.run(['git','clone','source','destination'])"''',
                           "unresolved relevant operation: cannot parse Python program"),
        RecordedPolicyCase("quoted-clone-before-error", "Phase 41t command review",
                           'git cl""one source destination\necho "', "git clone"),
        RecordedPolicyCase("multiline-clone-before-error", "Phase 41t command review",
                           """python3 - <<'EOF'
import subprocess
subprocess.run(['git',
'clone', 'a', 'b'])
EOF
if then fi""", "git clone"),
        RecordedPolicyCase("clone-after-unsupported-ansi-escape", "Phase 41t shell lexer recovery",
                           r"echo $'\q'; git clone a b", "git clone"),
        RecordedPolicyCase("expanded-executable", "Phase 41t command review",
                           '''python3 -c "import os; os.system('$GIT worktree add /tmp/x')"''',
                           "unresolved relevant operation: cannot resolve executable name"),
        RecordedPolicyCase("sequence-reassignment", "Phase 41t command review",
                           'runner=git;runner=echo;"$runner" clone source destination', ""),
    )


def invocation_semantic_cases() -> tuple[RecordedPolicyCase, ...]:
    """Independent expected results at interpreter, word and descriptor boundaries."""
    programs: tuple[tuple[str, str | list[str], str], ...] = (
        ("python-double-version", ["python3", "-VV"], ""),
        ("python-help-short", ["python3", "-h"], ""),
        ("python-help-question", ["python3", "-?"], ""),
        ("python-help-env", ["python3", "--help-env"], ""),
        ("python-help-xoptions", ["python3", "--help-xoptions"], ""),
        ("python-help-all", ["python3", "--help-all"], ""),
        ("python-warning-operand", ["python3", "-W", "--help", "-c", "import subprocess; subprocess.run(['git','clone','a','b'])"], "git clone"),
        ("python-xoption-operand", ["python3", "-X", "--version", "-c", "import subprocess; subprocess.run(['git','clone','a','b'])"], "git clone"),
        ("python-command-boundary", ["python3", "-c", "import subprocess; subprocess.run(['git','clone','a','b'])", "--version"], "git clone"),
        ("python-script-boundary", ["python3", "--", "--version"], ""),
        ("python-information-expansion", 'python3 --version "$(git clone a b)"', "git clone"),
        ("bash-help", ["bash", "--help"], ""),
        ("zsh-version", ["zsh", "--version"], ""),
        ("zsh-help", ["zsh", "--help"], ""),
        ("bash-command-boundary", ["bash", "-c", "git clone a b", "--help"], "git clone"),
        ("bash-option-operand", ["bash", "--rcfile", "--help", "-c", "git clone a b"], "git clone"),
        ("bash-short-option-operand", ["bash", "-O", "--version", "-c", "git clone a b"], "git clone"),
        ("bash-lone-dash-script", ["bash", "-", "./script.sh"], ""),
        ("bash-script-dash-version", ["bash", "--", "--version"], ""),
        ("bash-short-h-is-not-help", ["bash", "-h", "-c", "git clone a b"], "git clone"),
        ("array-keywords", 'words=(if case for while); printf \'%s\\n\' "${words[@]}"', ""),
        ("array-arithmetic", 'words=("$((1 << 2))")', ""),
        ("array-nested-arithmetic", 'words=("$(printf %s "$((1 << 2))")")', ""),
        ("array-process-case", 'words=(<(case x in x) printf ok;; esac))', ""),
        ("array-quoted-data", "words=('$(git clone a b)')", ""),
        ("array-command-substitution", 'words=("$(git clone a b)")', "git clone"),
        ("array-process-forbidden", 'words=(<(case x in x) git clone a b;; esac))', "git clone"),
        ("array-arithmetic-substitution", 'words=("$((1 + $(git clone a b)))")', "git clone"),
        ("parameter-nested-arithmetic", 'printf %s "${unset:-$((1 << 2))}"', ""),
        ("nested-case-safe", 'echo "$(case x in x) date;; esac)"', ""),
        ("nested-case-forbidden", 'echo "$(case x in x) git clone a b;; esac)"', "git clone"),
        ("output-duplication", "bash -s 0<<< 'git status' 3<<< 'git clone a b' 0>&3", "git clone"),
        ("output-duplication-safe", "bash -s 0<<< 'git clone a b' 3<<< 'git status' 0>&3", ""),
        ("duplication-replacement", "bash -s 3<<< 'git clone a b' 0>&3 0<<< 'git status'", ""),
        ("duplication-replaced-before-read", "bash -s 3<<< 'git status' 3<<< 'git clone a b' 0>&3", "git clone"),
        ("output-move", "bash -s 3<<< 'git clone a b' 0>&3-", "git clone"),
        ("input-move", "bash -s 3<<< 'git clone a b' 0<&3-", "git clone"),
        ("moved-input-replaced", "bash -s 3<<< 'git clone a b' 0>&3- 0<<< 'git status'", ""),
        ("closed-input", "bash -s 0<<< 'git status' 0>&-", "unresolved relevant operation: interpreter stdin is closed"),
        ("closed-duplicate", "bash -s 3<<< 'git status' 3<&- 0>&3", "unresolved relevant operation: interpreter stdin is closed"),
        ("moved-source-closed", "bash -s 3<<< 'git status' 0>&3- 0<&3", "unresolved relevant operation: interpreter stdin is closed"),
        ("output-invalidates-input", "bash -s 0<<< 'git status' 0>file", "unresolved relevant operation: cannot resolve redirected interpreter stdin"),
        ("file-invalidates-input", "bash -s 0<<< 'git status' 0<file", "unresolved relevant operation: cannot resolve redirected interpreter stdin"),
        ("read-write-invalidates-input", "bash -s 0<<< 'git status' 0<>file", "unresolved relevant operation: cannot resolve redirected interpreter stdin"),
        ("bash-long-after-short", ["bash", "-l", "--version"], "unresolved relevant operation: unsupported shell long option position"),
        ("posix-sh-no-python-help", ["sh", "-h", "-c", "git clone a b"], "git clone"),
    )
    return tuple(RecordedPolicyCase(name, "Astra r4 semantic matrix (manual expectation)", command, expected)
                 for name, command, expected in programs)


def heredoc_policy_cases() -> tuple[RecordedPolicyCase, ...]:
    body = "$X\n" * 4096
    budget_reason = "unresolved relevant operation: the shell target scan reached its work limit"
    closed_reason = "unresolved relevant operation: interpreter stdin is closed"
    interpreter = f"bash -s 3<<DOC 0<&3\n{body}DOC"
    python = ("import subprocess; subprocess.run(['bash', '-c', 'bash -s 0<&-']); "
              f"subprocess.run(['bash', '-c', {interpreter!r}])")
    cases: tuple[tuple[str, str | list[str], str], ...] = (
        ("heredoc-data-needs-no-render", f"cat <<DOC\n{body}DOC", ""),
        ("heredoc-data-keeps-earlier-refusal", f"git clone source destination; cat <<DOC\n{body}DOC", "git clone"),
        ("heredoc-interpreter-render-limit", interpreter, budget_reason),
        ("heredoc-refusal-before-render-limit", f"bash -s <<DOC\n$(git clone source destination)\n{body}DOC", "git clone"),
        ("heredoc-unresolved-before-render-limit", f"bash -s <<DOC\n$(bash -s 0<&-)\n{body}DOC", closed_reason),
        ("python-nested-heredoc-budget", ["python3", "-c", python], closed_reason),
        ("heredoc-quoted-delimiter", "python3 - <<'DOC'\n# $(git clone source destination)\npass\nDOC", ""),
        ("heredoc-escaped-dollar", "python3 - <<DOC\n# \\$(git clone source destination)\npass\nDOC", ""),
        ("heredoc-tabs-and-mixed-text",
         "python3 - <<-DOC\n\timport subprocess\n" + "\tsubprocess.run(['git', 'clone', '$X', 'destination'])\n\tDOC",
         "git clone"),
    )
    return tuple(RecordedPolicyCase(name, "generated heredoc inspection", command, expected)
                 for name, command, expected in cases)


def completed_shell_policy_cases(padding: int) -> tuple[RecordedPolicyCase, ...]:
    cases = (
        ("completed-nested-refusal", "bash -c 'git clone a b'", "git clone"),
        ("completed-nested-unresolved", "bash -c 'bash -s 0<&-'",
         "unresolved relevant operation: interpreter stdin is closed"),
        ("completed-harmless-prefix", "bash -c true",
         "unresolved relevant operation: the shell target scan reached its work limit"),
        ("completed-after-syntax-error", ")\nbash -c 'git clone a b'", "git clone"),
        ("completed-compound-state", """if true; then script='git clone a b'; else script='git status'; fi; bash -c "$script" """,
         "git clone"),
        ("completed-recovered-heredoc", ")\nbash -s <<'DOC'; printf marker\ngit clone a b\nDOC", "git clone"),
    )
    body = "x" * padding + "\nLATE"
    budget_reason = "unresolved relevant operation: the shell target scan reached its work limit"
    closed_stdin = "unresolved relevant operation: interpreter stdin is closed"
    heredocs = (
        ("completed-heredoc-refusal", "bash -s first <<'DOC'; cat <<'LATE'\ngit clone a b\nDOC", "git clone"),
        ("completed-heredoc-unresolved", "bash -s first <<'DOC'; cat <<'LATE'\nbash -s 0<&-\nDOC", closed_stdin),
        ("completed-heredoc-harmless", "bash -s first <<'DOC'; cat <<'LATE'\ntrue\nDOC", budget_reason),
        ("completed-heredoc-two-inputs",
         "bash -s first <<'START' <<'DOC'; cat <<'LATE'\n# data\nSTART\ngit clone a b\nDOC", "git clone"),
        ("completed-heredoc-pipeline",
         "printf pipe | bash -s first <<'DOC'; cat <<'LATE'\ngit clone a b\nDOC", "git clone"),
        ("completed-heredoc-compound",
         "{ bash -s first <<'DOC'; }; cat <<'LATE'\ngit clone a b\nDOC", "git clone"),
        ("completed-heredoc-before-compound",
         "bash -s first <<'DOC'; { cat <<'LATE'\ngit clone a b\nDOC", "git clone"),
    )
    bounded = tuple((name, f"{source}\n# " + "x" * padding, expected) for name, source, expected in cases)
    with_heredocs = tuple(
        (name, f"{source}\n{body}" + ("\n}" if name == "completed-heredoc-before-compound" else ""), expected)
        for name, source, expected in heredocs
    )
    return tuple(RecordedPolicyCase(name, "completed shell inspection", f"printf once; {source}", expected)
                 for name, source, expected in (*bounded, *with_heredocs))


def malformed_shell_policy_cases() -> tuple[RecordedPolicyCase, ...]:
    closed_stdin = "unresolved relevant operation: interpreter stdin is closed"
    cases = (
        ("refusal-before-malformed", "bash -c 'git clone a b'; )", "git clone"),
        ("harmless-before-malformed", r"echo $'\q'; git status", ""),
        ("malformed-heredoc-before-closing-operator", "cat <<DOC; git clone a b; )\n", "git clone"),
        ("malformed-before-refusal", r"echo $'\q'; bash -c 'git clone a b'", "git clone"),
        ("parser-error-same-line", ") git clone a b", "git clone"),
        ("parser-error-consumed-compound", "(git clone a b", "git clone"),
        ("completed-before-parser-error", "git clone a b )", "git clone"),
        ("lexer-then-parser-error", r"echo $'\q'; ) git clone a b", "git clone"),
        ("parser-error-before-heredoc", ") bash -s <<'DOC'\ngit clone a b\nDOC", "git clone"),
        ("recovery-before-budget-limit", ") git clone a b\n# " + "x" * 140_000, "git clone"),
    )
    clone = ("git", "clone", "a", "b")
    inline_owner = ("bash", "-c", "git clone a b")
    stdin_owner = ("bash", "-s")
    inline = "bash -c 'git clone a b' <<EOF"
    unfinished = "\ngit clone ignored destination"
    complete = "\ngit clone a b\nDOC"
    nested = "bash -s 0<&-"
    nested_owner = ("bash", "-c", nested)
    nested_recovery = ") " + nested
    python = 'import subprocess; subprocess.run("bash -s 0<&-", shell=True)'
    long_script = "git clone a b; # " + "x" * 180
    separators = (
        ("trailing-pipe", nested + " |"),
        ("leading-pipe", "| " + nested),
        ("pipe-before-semicolon", nested + " | ;"),
    )
    nested_separators = tuple(
        (f"{name}-{location}", source, closed_stdin, (owner, stdin_owner))
        for name, command in separators
        for location, source, owner in (
            ("shell", shlex.join(("bash", "-c", command)), ("bash", "-c", command)),
            ("substitution", f"echo $({command})", ("echo", shell_syntax.UNKNOWN_VALUE)),
            ("backticks", f"echo `{command}`", ("echo", shell_syntax.UNKNOWN_VALUE)),
            ("heredoc", f"cat <<DOC\n$({command})\nDOC", ("cat",)),
        )
    )
    visit_cases = (
        *((name, source, closed_stdin, (stdin_owner,)) for name, source in separators),
        *nested_separators,
        ("trailing-pipe-and", nested + " |&", closed_stdin, (stdin_owner,)),
        ("double-pipe-operator", nested + " | |&", closed_stdin, (stdin_owner,)),
        ("pipe-before-newline", nested + " |\n", closed_stdin, (stdin_owner,)),
        ("pipe-before-close-paren", f"({nested} |)", closed_stdin, (stdin_owner,)),
        ("pipe-before-close-brace", f"{{ {nested} | }}", closed_stdin, (stdin_owner,)),
        ("pipe-before-fi", f"if true; then {nested} | fi", closed_stdin, (("true",), stdin_owner, ("true",))),
        ("pipe-before-done", f"while true; do {nested} | done", closed_stdin, (("true",), stdin_owner)),
        ("pipe-before-esac", f"case x in x) {nested} | esac", closed_stdin, (stdin_owner,)),
        ("array-with-pending-heredoc", "bash -s <<'EOF' 0<&- values=(\nitem\n)\nEOF", closed_stdin,
         (("bash", "-s", "values=" + shell_syntax.UNKNOWN_VALUE),)),
        ("unclosed-array", nested + " values=(", "", (stdin_owner,)),
        ("quoted-embedded-segment", nested + " ${x:-'$('}", "", (stdin_owner,)),
        ("unterminated-heredoc-inline-eof", inline, "git clone", (inline_owner, clone)),
        ("unterminated-heredoc-inline-body", inline + unfinished, "git clone", (inline_owner, clone)),
        ("unterminated-heredoc-stdin-body", "bash -s <<EOF" + unfinished, "", (stdin_owner,)),
        ("unterminated-heredoc-expansion", "cat <<EOF\n$(git clone a b)", "", (("cat",),)),
        ("parser-error-before-unterminated-heredoc", ") " + inline, "git clone", (inline_owner, clone)),
        ("complete-heredoc-before-incomplete", "bash -s <<DOC 3<<EOF" + complete + unfinished,
         "git clone", (stdin_owner, clone)),
        ("incomplete-heredoc-replaces-complete", "bash -s <<DOC <<EOF" + complete + unfinished,
         "", (stdin_owner,)),
        ("delimited-heredoc-with-invalid-expansion", "bash -s <<DOC\ngit clone a b\n# $(\nDOC",
         "git clone", (stdin_owner, clone)),
        ("unterminated-heredoc-closed-stdin", "bash -s <<EOF 0<&-\nplain text", "", (stdin_owner,)),
        ("recovered-buffered-unresolved", nested + " )", "", (stdin_owner,)),
        ("recovered-unresolved-before-refusal", nested_recovery + "; git clone a b", "git clone", (stdin_owner, clone)),
        ("unresolved-before-malformed", nested + "; )", closed_stdin, (stdin_owner,)),
        ("recovered-nested-unresolved", ") " + shlex.join(nested_owner), "", (nested_owner, stdin_owner)),
        ("recovered-substitution-unresolved", f") echo $({nested})", "",
         (("echo", shell_syntax.UNKNOWN_VALUE), stdin_owner)),
        ("recovered-python-unresolved", ") " + shlex.join(("python3", "-c", python)), "",
         (("python3", "-c", python), stdin_owner)),
        ("nested-recovery-restores-parent", shlex.join(("bash", "-c", nested_recovery)) + "; " + nested,
         closed_stdin, (("bash", "-c", nested_recovery), stdin_owner, stdin_owner)),
        ("complete-heredoc-expansion-error-unresolved", f"bash -s <<DOC\n{nested}\n# $(\nDOC",
         "", (stdin_owner, stdin_owner)),
        ("dropped-unresolved-before-budget", ") " + shlex.join(nested_owner) + "\n# " + "x" * 600,
         "", (nested_owner, stdin_owner)),
        ("recovered-refusal-before-nested-budget", ") " + shlex.join(("bash", "-c", long_script)),
         "git clone", (("bash", "-c", long_script), clone)),
    )
    return (
        *(RecordedPolicyCase(name, "completed shell inspection", source, expected)
          for name, source, expected in cases),
        *(RecordedPolicyCase(name, "completed shell inspection", source, expected, visits)
          for name, source, expected, visits in visit_cases),
    )


def repair_policy_cases() -> tuple[RecordedPolicyCase, ...]:
    return (ordinary_agent_corpus() + invocation_semantic_cases() + heredoc_policy_cases()
            + completed_shell_policy_cases(140_000) + malformed_shell_policy_cases())


class CopyGuardTests(unittest.TestCase):
    root: Path = Path()
    repo: Path = Path()
    seed: ClassVar[ImmutableGitSeed]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        root = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        cls.seed = ImmutableGitSeed.create(root, "main", "Guard Tests", "guard@example.invalid",
                                           {"tracked": "source\n"})

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "checkout"
        self.seed.copy_to(self.repo, self.root / "origin.git")

    def test_hook_refuses_each_repository_tree_making_form(self) -> None:
        (self.root / ".claude").symlink_to(self.repo, target_is_directory=True)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.root)})))
        source = shlex.quote(str(self.repo))
        commands = [
            f"git clone {source} destination",
            f"git -c advice.detachedHead=false clone --shared {source} destination",
            f"git -C {source} worktree add destination HEAD",
            f"env MODE=test command git clone {source} destination",
            f"bash -lc 'git clone {source} destination'",
            f"cp -a {source} destination", f"cp -r {source} destination",
            f"cp -R {source}/. destination", f"cp --archive {source} destination",
            f"cp -a -t destination {source}", f"rsync -a {source}/ destination/",
            f"cd {source} && cp -a . destination",
            f'repo={source}; cp -a "$repo" destination',
            'git worktree add /tmp/x -b y',  # Command 16.
            'R=/tmp/x; git worktree add "$R" -b y',  # Command 17.
            'git clone ~/.claude /tmp/x',  # Command 18.
            'cp -r ~/.claude /tmp/x',  # Command 19.
            'python3 - <<\'EOF\'\nimport subprocess\nsubprocess.run(["git", "worktree", "add", "/tmp/x"])\nEOF',  # Command 20.
            'P=/tmp/x; python3 - <<EOF\nimport subprocess\nsubprocess.run(["git", "worktree", "add", "$P"])\nEOF',  # Command 21.
            'python3 -c "import subprocess; subprocess.run([\'git\', \'clone\', \'$HOME/.claude\', \'/tmp/x\'])"',  # Command 22.
        ]
        for command in commands:
            with self.subTest(command=command):
                reason = copy_guard.hook_refusal(json.dumps({
                    "tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.root),
                }))
                self.assertIn("copies.py run", reason)
                self.assertIn("Example:", reason)
                self.assertIn("copies.py", copy_guard.refusal(command, self.root))

    def test_worktree_git_pointer_also_counts_as_repository_source(self) -> None:
        linked = self.root / "linked worktree"
        _ = subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "--detach", str(linked)],
                           check=True, capture_output=True, timeout=10)
        self.assertTrue((linked / ".git").is_file())
        self.assertIn("copies.py run", copy_guard.refusal(f"cp -a {shlex.quote(str(linked))} destination", self.root))

    def test_original_worktree_helper_is_allowed_but_bare_worktree_add_is_refused(self) -> None:
        scripts = Path(__file__).resolve().parents[1]
        helper = scripts / "worktree/make_worktree.sh"
        workspace = self.root / "workspace"
        checkout = workspace / "origin/original/work"
        repository = self.root / "rust/origin"
        config = self.root / "config"
        config.mkdir()
        _ = (config / "build_folders.conf").write_text(
            f"roots.workspace={workspace}\nroots.build={self.root / 'build'}\n"
            + build_folders_test_support.worktree_build_root_settings(self.root / "build")
            + conf_fixture.main_checkout_setting("origin", repository)
            + "# range: 0..1\nlocks.probe_wait_seconds=0.05\n# range: 0.001..1\nlocks.probe_retry_seconds=0.005\n")
        copies_config = config / "copies.conf"
        _ = copies_config.write_text("# range: 0.001..\ngit_timeout_seconds=5\n")
        repository.parent.mkdir()
        _ = self.repo.rename(repository)
        staff_file = self.root / "staff.json"
        showrunner = str(uuid4())
        _ = staff_file.write_text(json.dumps({"schema": 2, "rows": [
            {"id": showrunner, "parent": None, "kind": "showrunner", "name": "fixture"},
            {"id": str(uuid4()), "parent": showrunner, "kind": "unit", "name": "original", "unit_type": "direct",
             "worktree": {"machine": conf.local_host_key_name(), "path": str(repository), "state": "present"}},
        ]}))
        request = ["bash", str(helper), "origin", "original", "work"]
        command = shlex.join(request)
        self.assertEqual(copy_guard.refusal(command, repository), "")
        self.assertIn("copies.py run", copy_guard.refusal(
            shlex.join(["git", "worktree", "add", str(checkout), "-b", "original-work"]), repository))
        refusal = copy_guard.hook_refusal(json.dumps({
            "tool_name": "Bash", "cwd": str(repository),
            "tool_input": {"command": shlex.join(["git", "worktree", "add", str(checkout), "-b", "original-work"])},
        }))
        self.assertIn("copies.py run", refusal)
        self.assertIn("worktrees.py make <repo> <unit> <short-name>", refusal)
        result = subprocess.run(request,
                                cwd=repository, text=True, capture_output=True, timeout=10, check=False,
                                env={**os.environ, "HOME": str(self.root), "CONF_DIR": str(config),
                                     "STAFF_FILE": str(staff_file),
                                     "WORKTREES_STATE_DIR": str(self.root / "worktree state")})
        self.assertEqual(result.returncode, 0, result.stderr)
        branch = subprocess.run(["git", "-C", str(checkout), "branch", "--show-current"],
                                text=True, capture_output=True, timeout=10, check=True).stdout.strip()
        self.assertEqual(branch, "original-work")
        self.assertTrue((checkout / ".git").is_file())

    def test_control_flow_and_substitutions_cannot_hide_tree_creation(self) -> None:
        source = shlex.quote(str(self.repo))
        makers = (f"git clone {source} destination", f"git -C {source} worktree add destination HEAD",
                  f"cp -a {source} destination", f"rsync -a {source}/ destination/")
        wrappers = ("if true; then {}; fi", "true && {}", "{{ {}; }}", "({})",
                    "case yes in yes) {};; esac", "for item in yes; do {}; done",
                    "while false; do {}; done", "until true; do {}; done", "echo $({})",
                    'echo "$({})"', "echo `{} `", "eval '{}'", "bash -c 'if true; then {}; fi'",
                    "function make_tree {{ {}; }}", "time -p {}", "coproc {}",
                    "coproc make_tree {{ {}; }}")
        for maker in makers:
            for wrapper in wrappers:
                command = wrapper.format(maker)
                with self.subTest(command=command):
                    self.assertIn("copies.py run", copy_guard.refusal(command, self.root))

    def test_substitution_and_recovery_use_bounded_parser_work(self) -> None:
        def inspect(source: str) -> tuple[str, int, int]:
            advance = shell_syntax.Lexer.advance
            expansion = shell_syntax.Lexer.expansion
            traversed = 0
            substitutions = 0

            def count_chars(lexer: shell_syntax.Lexer, count: int = 1) -> str:
                nonlocal traversed
                text = advance(lexer, count)
                traversed += len(text)
                return text

            def count_substitutions(lexer: shell_syntax.Lexer, *, process: bool = True) -> (
                shell_syntax.Literal | shell_syntax.Parameter | shell_syntax.Execution
            ):
                nonlocal substitutions
                if lexer.source.startswith("$(", lexer.position):
                    substitutions += 1
                return expansion(lexer, process=process)

            with (mock.patch.object(shell_syntax.Lexer, "advance", count_chars),
                  mock.patch.object(shell_syntax.Lexer, "expansion", count_substitutions)):
                reason = copy_guard.refusal(source, self.root)
            return reason, traversed, substitutions

        for depth in (3, 4, 5):
            command = "git clone source destination"
            for _ in range(depth):
                command = f'echo "$({command})"'
            for source in (command, f'{command}; echo "unterminated'):
                with self.subTest(depth=depth, recovery=source != command):
                    reason, traversed, _ = inspect(source)
                    self.assertTrue(reason.startswith("git clone:"), reason)
                    self.assertLessEqual(traversed, 2 * len(source))

            with self.subTest(depth=depth, heredoc=True):
                template = f"<<DOC\n# $({command})\nDOC"
                data = f"cat {template}"
                program = f"python3 - {template}"
                data_reason, data_chars, data_substitutions = inspect(data)
                program_reason, program_chars, program_substitutions = inspect(program)
                self.assertTrue(program_reason.startswith("git clone:"), program_reason)
                self.assertEqual(program_reason, data_reason)
                self.assertEqual(program_chars - len(program), data_chars - len(data))
                self.assertEqual(program_substitutions, data_substitutions)
                self.assertEqual(program_substitutions, depth + 1)

        inspect_command = copy_guard.ShellPolicy.command
        visited: list[tuple[str, ...]] = []

        def visit(policy: copy_guard.ShellPolicy, command: shell_syntax.SimpleCommand) -> copy_guard.PolicyOutcome:
            visited.append(tuple(word.literal().text for word in command.words))
            return inspect_command(policy, command)

        for case in completed_shell_policy_cases(600):
            with self.subTest(case=case.name, budget=512):
                visited.clear()
                inspection = copy_guard.CopyInspection(budget=shell_syntax.ShellBudget(512))
                with (mock.patch.object(copy_guard.ShellPolicy, "command", visit),
                      self.assertRaises(shell_syntax.ShellWorkLimit) as limit):
                    _ = copy_guard.inspect_shell(cast(str, case.command), self.root, inspection=inspection)
                outcome = inspection.exhausted(limit.exception)
                if case.expected.startswith("unresolved relevant operation: "):
                    self.assertEqual(outcome, copy_guard.UnresolvedOperation(
                        case.expected.removeprefix("unresolved relevant operation: ")))
                else:
                    self.assertEqual(outcome, copy_guard.ForbiddenOperation(case.expected))
                    self.assertEqual(visited.count(("git", "clone", "a", "b")), 1)
                    self.assertEqual(inspection.outcome, outcome)
                self.assertEqual(visited.count(("printf", "once")), 1)
                if case.name.startswith("completed-heredoc-"):
                    self.assertEqual(visited.count(("bash", "-s", "first")), 1)

        for case in malformed_shell_policy_cases():
            if case.name not in {"parser-error-before-heredoc", "recovery-before-budget-limit"}:
                continue
            with self.subTest(case=case.name):
                visited.clear()
                with mock.patch.object(copy_guard.ShellPolicy, "command", visit):
                    outcome = copy_guard.inspect_shell(cast(str, case.command), self.root)
                self.assertEqual(outcome, copy_guard.ForbiddenOperation(case.expected))
                self.assertEqual(visited.count(("git", "clone", "a", "b")), 1)
                if case.name == "parser-error-before-heredoc":
                    self.assertEqual(visited.count(("bash", "-s")), 1)

        before_visit: list[copy_guard.PolicyOutcome] = []
        work_limit = copy_guard.UnresolvedOperation("the shell target scan reached its work limit")
        budget_expectations = {
            "dropped-unresolved-before-budget": (copy_guard.NoForbiddenOperation(), work_limit),
            "recovered-refusal-before-nested-budget": (copy_guard.ForbiddenOperation("git clone"),
                                                       copy_guard.ForbiddenOperation("git clone")),
        }

        def visit_with_parent(policy: copy_guard.ShellPolicy, command: shell_syntax.SimpleCommand) -> copy_guard.PolicyOutcome:
            self.assertIs(policy.inspection.budget, inspection.budget)
            before_visit.append(inspection.outcome)
            return visit(policy, command)

        for case in malformed_shell_policy_cases():
            if not case.command_visits:
                continue
            with self.subTest(case=case.name):
                visited.clear()
                before_visit.clear()
                source = cast(str, case.command)
                with mock.patch.object(copy_guard.ShellPolicy, "command", visit_with_parent):
                    if case.name in budget_expectations:
                        inspection = copy_guard.CopyInspection(budget=shell_syntax.ShellBudget(512))
                        retained, expected = budget_expectations[case.name]
                        with self.assertRaises(shell_syntax.ShellWorkLimit) as limit:
                            _ = copy_guard.inspect_shell(source, self.root, inspection=inspection)
                        self.assertEqual(inspection.outcome, retained)
                        outcome = inspection.exhausted(limit.exception)
                    else:
                        inspection = copy_guard.CopyInspection()
                        outcome = copy_guard.inspect_shell(source, self.root, inspection=inspection)
                        expected = (copy_guard.UnresolvedOperation(case.expected.removeprefix("unresolved relevant operation: "))
                                    if case.expected.startswith("unresolved relevant operation: ")
                                    else copy_guard.ForbiddenOperation(case.expected) if case.expected
                                    else copy_guard.NoForbiddenOperation())
                owner, *program = case.command_visits
                if owner in program:
                    self.assertEqual(visited, [owner, *program])
                else:
                    self.assertEqual(visited.count(owner), 1)
                    self.assertEqual([command for command in visited if command != owner], program)
                self.assertEqual(outcome, expected)
                self.assertEqual(inspection.outcome, expected)
                if case.name in {"recovered-unresolved-before-refusal", "nested-recovery-restores-parent"}:
                    self.assertEqual(before_visit[-1], copy_guard.NoForbiddenOperation())

    def test_conditional_cd_and_assignment_do_not_hide_the_real_repository_source(self) -> None:
        ordinary = self.root / "documents"
        ordinary.mkdir()
        source = shlex.quote(str(self.repo))
        documents = shlex.quote(str(ordinary))
        for command in (f"(cd {documents}); cp -a . destination",
                        f"if false; then cd {documents}; fi; cp -a . destination",
                        f'repo={source}; if false; then repo={documents}; fi; cp -a "$repo" destination'):
            with self.subTest(command=command):
                self.assertIn("copies.py run", copy_guard.refusal(command, self.repo))

    def test_branch_arguments_require_linear_invocation_work(self) -> None:
        for count in (8, 12, 16):
            assignments = [f"if test condition; then value{index}=left; else value{index}=right; fi"
                           for index in range(count)]
            variables = [f"$value{index}" for index in range(count)]
            for arguments in (" ".join(f'"{value}"' for value in variables), '"' + "".join(variables) + '"'):
                for program in ("printf %s", "git clone"):
                    with self.subTest(variables=count, arguments=arguments, program=program):
                        command = "; ".join([*assignments, program + " " + arguments])
                        with mock.patch.object(copy_guard, "inspect_invocation", wraps=copy_guard.inspect_invocation) as inspected:
                            reason = copy_guard.refusal(command, self.root)
                        if program == "git clone":
                            self.assertIn("copies.py run", reason)
                        else:
                            self.assertEqual(reason, "")
                        self.assertLessEqual(inspected.call_count, 4 * count + copies.guard_choice_limit() + 1)

        values = "".join(f"${{value{index}}}" for index in range(6))

        def branches(left: str, right: str) -> list[str]:
            return [f"if test condition; then value{index}={left}; else value{index}={right}; fi"
                    for index in range(6)]

        case_programs = ("case 0 in\n" + "\n".join(
            f"{index}) program='git clone . /tmp/out-{index}';;" for index in range(33)) + "\nesac")
        rows = (
            ("shell-printf-above-choice-limit", branches("left", "right"), 'bash -c "printf %s ' + values + '"', ""),
            ("shell-clone-above-choice-limit", branches("left", "right"), 'bash -c "git clone ' + values + ' dest"', "git clone:"),
            ("shell-runner-above-choice-limit", branches("git", "''"),
             'runner="' + values + '"; bash -c "$runner clone source destination"',
             "unresolved relevant operation: cannot resolve executable name"),
            ("copytree-above-choice-limit", branches("./", "././"),
             'python3 -c "import shutil;shutil.copytree(\'' + values + '.\',\'/tmp/out\')"',
             "unresolved relevant operation: cannot resolve interpreter program choices"),
            ("git-options-above-choice-limit", branches("/", "//"),
             'bash -c "/tmp/git-bin' + values + 'git -C . clone . /tmp/out"',
             "unresolved relevant operation: cannot resolve interpreter program choices"),
            ("eval-above-choice-limit", [case_programs], 'eval "$program"',
             "unresolved relevant operation: cannot resolve interpreter program choices"),
        )
        for name, assignments, program, expected in rows:
            with self.subTest(case=name):
                reason = copy_guard.refusal("; ".join([*assignments, program]), self.repo)
                if expected:
                    self.assertTrue(reason.startswith(expected), reason)
                    if expected == "git clone:":
                        self.assertIn("copies.py", reason)
                else:
                    self.assertEqual(reason, "")

    def test_unparseable_shell_is_refused_instead_of_silently_allowed(self) -> None:
        self.assertIn("copies.py run", copy_guard.refusal('git clone "unterminated', self.root))
        for command, unreadable in (('"$(cat command-file)" source destination', "executable"),
                                    ("$unknown source destination", "executable")):
            with self.subTest(command=command):
                reason = copy_guard.refusal(command, self.root)
                self.assertIn(unreadable, reason)
                self.assertNotIn("copies.py", reason)

    def test_passes_the_service_and_non_repository_copy_commands(self) -> None:
        ordinary = self.root / "documents"
        ordinary.mkdir()
        commands = [
            f"python3 ~/.claude/scripts/copies/copies.py run --repo {self.repo} --commit HEAD -- true",
            "copies.py run --repo . --commit HEAD -- true",
            "python3 -m scripts.copies.copies run --repo . --commit HEAD -- true",
            f"cp -a {ordinary} destination", f"rsync -a {ordinary}/ destination/",
            f"cp {self.repo}/tracked destination", "git worktree list", "git status",
            "echo 'git clone source destination'", "# git clone source destination\ngit status",
            "cat <<'DOC'\ngit clone source destination\nDOC",
            'echo "unterminated', "if true; then git status",
            "bash <<DOC\necho $DYNAMIC\nDOC",
            'bash -c "$(printf \'git status\')"',
            'set -o pipefail; s=$(date +%s.%N); python3 ~/.claude/scripts/test_times/show.py top 2>&1; rc=$?; e=$(date +%s.%N); echo "rc=$rc"; python3 -c "print(f\'{$e-$s:.2f} s\')"',  # Command 1.
            'f=$(ls -t /tmp/claude/unit/8bf65047-bbca-4bf7-819b-f44a96b6b053/mesh_runs/*.json | head -3 | tail -1); python3 -c "import json;d=json.load(open(\'$f\'));print(d.get(\'command\'))"; tail -5 ${f%.json}.log',  # Command 2.
            'C=/home/natepiano/worktrees/claude-build-followups-sdlc\npython3 - <<EOF\nimport re\nt=open("$C/docs/plans/sdlc-log.md").read()\nfor m in re.finditer(r\'staff\\.py (pause|resume)\', t):\n    print(m.start(), t[max(0,m.start()-300):m.start()+300].replace(\'\\n\',\' | \'))\n    print(\'----\')\nEOF\n',  # Command 3.
            'D=/tmp/claude/unit/1ce2e169-3129-4f89-b65d-25ead85f2048; R=$D/mesh_runs/20261104T093208-4066008-5de9; python3 - <<EOF\nimport json\nr=json.load(open("$R.json")); print(r.get("status"), r.get("pid"))\nEOF\nPID=$(python3 -c "import json;print(json.load(open(\'$R.json\'))[\'pid\'])"); ps -p $PID -o args= | cut -c1-200; ',  # Command 4.
            'f=$(find ~/.claude/scripts -name work_order.py | head -1); echo $f; python3 $f --help 2>&1 | head -15',  # Command 5.
            'f=$(ls ~/.claude/scripts/*/worker_panes.py | head -1); echo $f; python3 $f close --help 2>&1 | head -12',  # Command 6.
            'tail -c 300000 /home/natepiano/.codex/sessions/2026/10/16/rollout-2026-10-16T00-19-57-01a142f0-279f-71f1-812e-dafdc7d51bf6.jsonl | python3 -c \'import sys,json\nlines=sys.stdin.read().splitlines()[1:]\nout=[]\nfor l in lines:\n  try: d=json.loads(l)\n  except: continue\n  p=d.get("payload",{});t=p.get("type")\n  if t in ("token_count","reasoning"): continue\n  s=p.get("message") or p.get("arguments") or p.get("output") or p.get("content") or ""\n  out.append(f"{d.get(\\"timestamp\\",\\"\\")[11:19]} {t} {str(s)[:260]}")\nprint("\\n".join(out[-30:]))\'',  # Command 7.
            'cd /home/natepiano/rust/cargo-liner-port; S=/tmp/claude/unit/b6e56837-8fc7-4cd5-ba71-0ff1c804cfd1; ls $S/phases/4g/ | grep -i "diff\\|review_prompt"; git status --short | grep \'^??\'; ~/.claude/scripts/lib/py ~/.claude/scripts/direct/findings.py status --session-dir $S --phase 4g > $SP/dev/null 2>&1; ~/.claude/scripts/lib/py ~/.claude/scripts/direct/findings.py status --session-dir $S --phase 4g | python3 -c \'import json,sys; [print(f"- {f[\\"id\\"]} ({f[\\"severity\\"]}) {f[\\"file\\"]}:{f.get(\\"line\\") or \\"\\"} — {f[\\"title\\"]} [{f[\\"state\\"]}]") for f in json.load(sys.stdin)["findings"]]\'',  # Command 8.
            'for a b in 2_a 2_b 2_b 2_c 2_c 2_d; do echo "$a->$b $(magick compare -metric AE -fuzz 5% $a.png $b.png null: 2>&1)"; done; ls',  # Command 9.
            'F=/tmp/claude/unit/b090f8f1-cf8e-4d44-8e52-b223d94de9cc/phases/16/impl_summary.txt; wc -l $F; grep -n "^Driver\\|python3\\|import resource\\|^```" $F | head',  # Command 10.
            'L=/tmp/claude/unit/b6e56837-8fc7-4cd5-ba71-0ff1c804cfd1/phases/4/live; cat $L/live2.log; ls -la $L/shots_final | head -40; O=$L/shots_final; echo ---RESCAN-TXT; sed -n 1,14p $O/color-3-after-rescan.txt 2>/dev/null | cut -c1-110; echo; for f in color-3-after-rescan nocolor-3-after-rescan; do echo "== $f"; grep -c $\'\\x1b\\[[0-9;]*9[;m]\' $O/$f.ansi; grep -n \'doomed\' $O/$f.ansi | cut -c1-200 | head -3; grep -n \'alpha\' $O/$f.ansi | cut -c1-200 | head -3; done; echo ---STATE; cat $L/xdg/cache/cargo-port/ci/tree_state.toml 2>/dev/null; sed -n 1,200p $L/live2.sh | grep -n "settle\\|^#" | head -30',  # Command 11.
            'L=/tmp/claude/unit/b6e56837-8fc7-4cd5-ba71-0ff1c804cfd1/phases/4/live; tail -n 14 /tmp/claude-1000/-home-natepiano-rust-cargo-liner-port/56f73864-53c9-41fe-9ca0-532173a1e73b/tasks/b8h7appxk.output | cut -c1-120; cd $L/shots_final; ls *.txt | tr \'\\n\' \' \'; echo; for f in color-1-before-delete color-2-after-delete color-3-after-rescan nocolor-1-before-delete nocolor-2-after-delete nocolor-3-after-rescan; do echo "== $f"; grep -n "doomed" $f.txt | cut -c1-70 | head -n 3; grep -c "" $f.txt >/dev/null; done; echo "== ansi strike"; for f in color-2-after-delete color-3-after-rescan nocolor-2-after-delete nocolor-3-after-rescan; do echo "$f: $(grep -a \'doomed\' $f.ansi | head -n 1 | grep -ac $\'\\x1b\\[[0-9;]*9[;m]\')"; done; sed -n 1,14p color-3-after-rescan.txt | cut -c1-70',  # Command 12.
            'python3 - <<\'EOF\'\nimport json,os\nsp=os.path.expanduser(\'~/.local/state/showrunner/sdlc/session/showrunner_state.json\')\ns=json.load(open(sp))\ns[\'next\'][0]=s[\'next\'][0]+" | DEVTOOLS ROWS IN 09:26 (code green ETAs): 1 impl2 10:15; 2 item2 10:00; 3 item3 09:45; 4 item4 09:45; 5 item5 10:15; 6 test 10:30; 7 item7 10:45; 8 item8 10:15; 9 fix 10:00; 10 item10 10:30; 11 item11 09:45; 12 item12 09:45; 13 item13 GREEN; 14 item14 10:45; 15 3t item15 GREEN, checkpoint 10:05; 16 claim-lock item16 10:15; 17 first-parent item17 09:50, hash 10:20. Landings: 3t 10:05; 3x 11:00; 4o 11:00; 4a 11:30; 4d 11:30; 7o 10:45. WAIT herdr rows.")\njson.dump(s,open(sp,\'w\'),indent=2)\nEOF',  # Command 13.
            'for f in scripts/worktree/*.sh; do bash -n "$f"; done',  # Command 14.
            'S=/tmp/claude/unit/x; python3 - <<EOF\nprint("$S")\nEOF',  # Command 15.
        ]
        for command in commands:
            with self.subTest(command=command):
                self.assertEqual(copy_guard.refusal(command, self.root), "")
                self.assertEqual(copy_guard.hook_refusal(json.dumps({
                    "tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.root)})), "")

    def test_service_mention_does_not_exempt_an_unrelated_clone(self) -> None:
        for command in (
            "echo copies.py; git clone source destination",
            "copies.py list && git clone source destination",
            "python3 helper.py copies.py; git clone source destination",
            "bash -c; git clone source destination",
        ):
            with self.subTest(command=command):
                reason = copy_guard.refusal(command, self.root)
                self.assertIn("copies.py run", reason)
                self.assertTrue(reason.startswith("git clone:"))
                hook_reason = copy_guard.hook_refusal(json.dumps({
                    "tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.root)}))
                self.assertTrue(hook_reason.startswith("git clone:"))
                self.assertIn("copies.py", hook_reason)

    def test_non_bash_and_invalid_payloads_do_not_change_other_hooks(self) -> None:
        for payload in (
            "not json", "[]", "{}", json.dumps({"tool_name": "Write", "tool_input": {"command": "git clone a b"}}),
        ):
            with self.subTest(payload=payload):
                self.assertEqual(copy_guard.hook_refusal(payload), "")
        self.assertIn("copies.py run", copy_guard.hook_refusal(json.dumps({
            "tool_name": "Bash", "tool_input": {"command": ["git", "clone", "a", "b"]}, "cwd": str(self.root),
        })))

    def test_scan_fails_on_planted_python_shell_and_copytree_repository_calls(self) -> None:
        scripts = self.root / "scripts"
        scripts.mkdir()
        planted = {
            "clone.py": 'import subprocess\nsubprocess.run(["git", "clone", "--shared", "repo", "destination"])\n',
            "worktree.sh": '#!/bin/sh\ngit -C "$repo" worktree add "$tree" HEAD\n',
            "copy.py": 'import shutil\nshutil.copytree(repository, destination)\n',
            "copy.sh": '#!/bin/sh\ncp -a "$repo" "$destination"\n',
            "safe.py": 'import shutil\nshutil.copytree(state_directory, destination)\n',
        }
        for name, content in planted.items():
            _ = (scripts / name).write_text(content)
        findings = copy_guard.scan_scripts(scripts, allow_list={})
        self.assertEqual({finding.path.name for finding in findings}, {"clone.py", "worktree.sh", "copy.py", "copy.sh"})
        self.assertTrue(all(finding.line >= 1 for finding in findings))
        self.assertTrue(all("copies.py run" in str(finding) for finding in findings))

    def test_scan_finds_qualified_git_makers_without_refusing_git_reads(self) -> None:
        scripts = self.root / "scripts"
        scripts.mkdir()
        _ = (scripts / "crate_worker.py").write_text(
            'import copies as run\n'
            + 'run.git(repo, "clone", "--shared", str(repo), str(checkout))\n'
            + 'run.git(repo, "worktree", "add", str(checkout), "HEAD")\n'
            + 'run.git(repo, "show", "clone")\n')
        findings = copy_guard.scan_scripts(scripts, allow_list={})
        self.assertEqual([(finding.line, finding.operation) for finding in findings],
                         [(2, "git clone"), (3, "git worktree add")])

    def assert_import_policy(self, program: str) -> None:
        scripts = self.root / "scripts"
        scripts.mkdir(exist_ok=True)
        _ = (scripts / "maker.py").write_text(program)
        expected = [(line, text.partition("# refused: ")[2])
                    for line, text in enumerate(program.splitlines(), 1) if "# refused: " in text]
        self.assertTrue(expected)
        findings = copy_guard.scan_scripts(scripts, allow_list={})
        self.assertEqual([(finding.line, finding.operation) for finding in findings], expected)

    def test_scan_tracks_dotted_module_imports(self) -> None:
        self.assert_import_policy(
            'import scripts.copies.copies\n'
            + 'scripts.copies.copies.git(repo, "clone", "a", "b")  # refused: git clone\n'
            + 'scripts.copies.copies.git(repo, "worktree", "add", "b", "HEAD")  # refused: git worktree add\n'
            + 'scripts.copies.copies.git(repo, "show", "clone")\n'
            + 'def shadow(scripts):\n'
            + '    scripts.copies.copies.git(repo, "clone", "a", "b")\n')

    def test_scan_tracks_from_import_module_aliases(self) -> None:
        self.assert_import_policy(
            'from scripts.copies import copies as run\n'
            + 'run.git(repo, "clone", "a", "b")  # refused: git clone\n'
            + 'run.git(repo, "worktree", "add", "b", "HEAD")  # refused: git worktree add\n'
            + 'run.git(repo, "status")\n'
            + 'def shadow(run):\n    run.git(repo, "clone", "a", "b")\n')

    def test_scan_tracks_function_local_imports(self) -> None:
        for statement, call in (
                ("import copies as run", "run.git"),
                ("from scripts.copies import copies as run", "run.git"),
                ("import scripts.copies.copies", "scripts.copies.copies.git"),
                ("from scripts.copies.copies import git as make", "make")):
            with self.subTest(statement=statement):
                self.assert_import_policy(
                    'def maker():\n'
                    + f'    {statement}\n'
                    + f'    {call}(repo, "clone", "a", "b")  # refused: git clone\n'
                    + f'    {call}(repo, "worktree", "add", "b", "HEAD")  # refused: git worktree add\n'
                    + f'    {call}(repo, "status")\n'
                    + 'def sibling():\n'
                    + f'    {call}(repo, "clone", "a", "b")\n')

    def test_scan_restores_aliases_after_reimports(self) -> None:
        for module in ("copies", "scripts.copies.copies"):
            with self.subTest(module=module):
                self.assert_import_policy(
                    f'import {module} as run\n'
                    + 'run = unrelated\n'
                    + 'run.git(repo, "clone", "a", "b")\n'
                    + f'import {module} as run\n'
                    + 'run.git(repo, "clone", "a", "b")  # refused: git clone\n'
                    + 'alias = run\n'
                    + 'alias.git(repo, "worktree", "add", "b", "HEAD")  # refused: git worktree add\n'
                    + f'from {module} import git as make\n'
                    + 'make(repo, "clone", "a", "b")  # refused: git clone\n'
                    + 'make = unrelated\n'
                    + 'make(repo, "clone", "a", "b")\n')

    def test_scan_resolves_global_binding_after_later_module_import(self) -> None:
        program = '''def make():
    global run
    run.git(repo, "clone", "a", "b")

from scripts.copies import copies as run
make()
'''
        findings = copy_guard.PythonPolicy(self.root / "maker.py").scan(ast.parse(program))
        self.assertEqual([(finding.line, finding.operation) for finding in findings], [(3, "git clone")])

    def test_scan_resolves_nonlocal_binding_after_later_enclosing_import(self) -> None:
        program = '''run = unrelated
def outer():
    def make():
        nonlocal run
        run.git(repo, "clone", "a", "b")

    from scripts.copies import copies as run
    make()
outer()
'''
        findings = copy_guard.PythonPolicy(self.root / "maker.py").scan(ast.parse(program))
        self.assertEqual([(finding.line, finding.operation) for finding in findings], [(5, "git clone")])

    def test_scan_keeps_local_shadowing_clean_after_later_imports(self) -> None:
        program = '''def parameter(run):
    run.git(repo, "clone", "a", "b")

def local():
    run.git(repo, "clone", "a", "b")
    run = unrelated

def outer():
    def make(run):
        run.git(repo, "clone", "a", "b")

    from scripts.copies import copies as run
    make(unrelated)

from scripts.copies import copies as run
parameter(unrelated)
local()
outer()
'''
        findings = copy_guard.PythonPolicy(self.root / "maker.py").scan(ast.parse(program))
        self.assertEqual(findings, [])

    def test_scan_finds_global_clone_called_before_module_rebinding(self) -> None:
        program = '''from scripts.copies import copies as run

def make(repo):
    global run
    run.git(repo, "clone", "source", "copy")

make(repo)
run = object()
'''
        findings = copy_guard.PythonPolicy(self.root / "maker.py").scan(ast.parse(program))
        self.assertEqual([(finding.line, finding.operation) for finding in findings], [(5, "git clone")])

    def test_scan_keeps_global_rebinding_before_definition_clean(self) -> None:
        program = '''from scripts.copies.copies import git as run
run = lambda *args: None

def make(repo):
    global run
    run(repo, "clone", "source", "copy")

make("repo")
'''
        findings = copy_guard.PythonPolicy(self.root / "maker.py").scan(ast.parse(program))
        self.assertEqual(findings, [])

    def test_scan_keeps_global_rebinding_before_only_call_clean(self) -> None:
        program = '''from scripts.copies.copies import git as run

def make(repo):
    global run
    run(repo, "clone", "source", "copy")

run = lambda *args: None
make("repo")
'''
        findings = copy_guard.PythonPolicy(self.root / "maker.py").scan(ast.parse(program))
        self.assertEqual(findings, [])

    def test_scan_finds_nonlocal_clone_called_before_enclosing_rebinding(self) -> None:
        program = '''def outer():
    from scripts.copies import copies as run

    def make(repo):
        nonlocal run
        run.git(repo, "clone", "source", "copy")

    make("repo")
    run = object()
outer()
'''
        findings = copy_guard.PythonPolicy(self.root / "maker.py").scan(ast.parse(program))
        self.assertEqual([(finding.line, finding.operation) for finding in findings], [(6, "git clone")])

    def test_scan_keeps_nonlocal_rebinding_before_only_call_clean(self) -> None:
        program = '''def outer():
    from scripts.copies.copies import git as run

    def make(repo):
        nonlocal run
        run(repo, "clone", "source", "copy")

    run = lambda *args: None
    make("repo")
outer()
'''
        findings = copy_guard.PythonPolicy(self.root / "maker.py").scan(ast.parse(program))
        self.assertEqual(findings, [])

    def test_scan_uses_each_module_call_binding_without_duplicate_findings(self) -> None:
        program = '''run = object()

def make(repo):
    global run
    run.git(repo, "clone", "source", "copy")

make("repo")
from scripts.copies import copies as run
make("repo")
make("repo")
run = object()
'''
        findings = copy_guard.PythonPolicy(self.root / "maker.py").scan(ast.parse(program))
        self.assertEqual([(finding.line, finding.operation) for finding in findings], [(5, "git clone")])

    def test_scan_finds_global_clone_at_module_call_in_branch(self) -> None:
        program = '''run = object()

def make(repo):
    global run
    run.git(repo, "clone", "source", "copy")

if selected:
    from scripts.copies import copies as run
    make("repo")
run = object()
'''
        findings = copy_guard.PythonPolicy(self.root / "maker.py").scan(ast.parse(program))
        self.assertEqual([(finding.line, finding.operation) for finding in findings], [(5, "git clone")])

    def test_scan_permits_imported_git_reads_before_module_rebinding(self) -> None:
        program = '''from scripts.copies import copies as run

def read(repo):
    global run
    run.git(repo, "show", "clone")

read("repo")
run = object()
'''
        findings = copy_guard.PythonPolicy(self.root / "maker.py").scan(ast.parse(program))
        self.assertEqual(findings, [])

    def test_scan_uses_final_global_binding_for_outside_callers(self) -> None:
        program = '''run = lambda *args: None

def make(repo):
    global run
    run(repo, "clone", "source", "copy")

make("repo")
from scripts.copies.copies import git as run
'''
        findings = copy_guard.PythonPolicy(self.root / "maker.py").scan(ast.parse(program))
        self.assertEqual([(finding.line, finding.operation) for finding in findings], [(5, "git clone")])

    def test_scan_finds_indirect_global_clone_before_module_rebinding(self) -> None:
        program = '''from scripts.copies import copies as run

def make(repo):
    global run
    run.git(repo, "clone", "source", "copy")

def invoke():
    make("repo")

invoke()
run = object()
'''
        findings = copy_guard.PythonPolicy(self.root / "maker.py").scan(ast.parse(program))
        self.assertEqual([(finding.line, finding.operation) for finding in findings], [(5, "git clone")])

    def test_scan_finds_indirect_nonlocal_clone_before_enclosing_rebinding(self) -> None:
        program = '''def outer():
    from scripts.copies import copies as run

    def make():
        nonlocal run
        run.git("repo", "clone", "source", "copy")

    def invoke():
        make()

    invoke()
    run = object()

outer()
'''
        findings = copy_guard.PythonPolicy(self.root / "maker.py").scan(ast.parse(program))
        self.assertEqual([(finding.line, finding.operation) for finding in findings], [(6, "git clone")])

    def test_scan_keeps_indirect_nonlocal_rebinding_before_call_clean(self) -> None:
        program = '''def outer():
    from scripts.copies import copies as run

    def make():
        nonlocal run
        run.git("repo", "clone", "source", "copy")

    def invoke():
        make()

    run = object()
    invoke()

outer()
'''
        findings = copy_guard.PythonPolicy(self.root / "maker.py").scan(ast.parse(program))
        self.assertEqual(findings, [])

    def test_scan_finds_global_clone_through_two_level_call_chain(self) -> None:
        program = '''from scripts.copies import copies as run

def make():
    global run
    run.git("repo", "clone", "source", "copy")

def b():
    make()

def a():
    b()

a()
run = object()
'''
        findings = copy_guard.PythonPolicy(self.root / "maker.py").scan(ast.parse(program))
        self.assertEqual([(finding.line, finding.operation) for finding in findings], [(5, "git clone")])

    def test_scan_ends_nested_recursion_and_reports_indirect_nonlocal_clone(self) -> None:
        program = '''def outer():
    from scripts.copies import copies as run

    def make():
        nonlocal run
        run.git("repo", "clone", "source", "copy")

    def invoke():
        def again():
            if repeat:
                invoke()
            make()
        again()

    invoke()
    run = object()

outer()
'''
        findings = copy_guard.PythonPolicy(self.root / "maker.py").scan(ast.parse(program))
        self.assertEqual([(finding.line, finding.operation) for finding in findings], [(6, "git clone")])

    def test_scan_tracks_global_bindings_despite_local_assignments(self) -> None:
        for module in ("copies", "scripts.copies.copies"):
            with self.subTest(module=module):
                self.assert_import_policy(
                    f'import {module} as run\n'
                    + 'def outer():\n'
                    + '    run = unrelated\n'
                    + '    def maker():\n'
                    + '        global run\n'
                    + '        run.git(repo, "clone", "a", "b")  # refused: git clone\n'
                    + '        run = unrelated\n'
                    + '        run.git(repo, "clone", "a", "b")\n'
                    + f'        import {module} as run\n'
                    + '        run.git(repo, "worktree", "add", "b", "HEAD")  # refused: git worktree add\n'
                    + '    run.git(repo, "clone", "a", "b")\n')

    def test_scan_tracks_nonlocal_bindings_despite_local_assignments(self) -> None:
        for module in ("copies", "scripts.copies.copies"):
            with self.subTest(module=module):
                self.assert_import_policy(
                    'run = unrelated\n'
                    + 'def outer():\n'
                    + f'    import {module} as run\n'
                    + '    def maker():\n'
                    + '        nonlocal run\n'
                    + '        run.git(repo, "clone", "a", "b")  # refused: git clone\n'
                    + '        run = unrelated\n'
                    + '        run.git(repo, "clone", "a", "b")\n'
                    + f'        import {module} as run\n'
                    + '        run.git(repo, "worktree", "add", "b", "HEAD")  # refused: git worktree add\n'
                    + 'run.git(repo, "clone", "a", "b")\n')

    def test_scan_respects_parameters_and_local_bindings_that_shadow_git_imports(self) -> None:
        scripts = self.root / "scripts"
        scripts.mkdir()
        _ = (scripts / "calls.py").write_text(
            'import copies as run\n'
            + 'run.git(repo, "clone", "a", "b")\n'
            + 'def parameter(run):\n    run.git(repo, "clone", "a", "b")\n'
            + 'def local():\n    run.git(repo, "clone", "a", "b")\n    run = unrelated\n'
            + 'def imported():\n    run.git(repo, "clone", "a", "b")\n')
        findings = copy_guard.scan_scripts(scripts, allow_list={})
        self.assertEqual([(finding.line, finding.operation) for finding in findings],
                         [(2, "git clone"), (9, "git clone")])

    def test_scan_respects_exception_variables_that_shadow_git_imports(self) -> None:
        scripts = self.root / "scripts"
        scripts.mkdir()
        _ = (scripts / "calls.py").write_text(
            'import copies as run\n'
            + 'run.git(repo, "clone", "a", "b")\n'
            + 'def caught():\n'
            + '    try:\n        operation()\n'
            + '    except Problem as run:\n        run.git(repo, "clone", "a", "b")\n')
        findings = copy_guard.scan_scripts(scripts, allow_list={})
        self.assertEqual([(finding.line, finding.operation) for finding in findings], [(2, "git clone")])

    def test_scan_honors_only_configured_originals_and_isolated_test_inputs(self) -> None:
        scripts = self.root / "scripts"
        allowed = scripts / "production/add_unit.py"
        allowed.parent.mkdir(parents=True)
        program = 'import subprocess\nsubprocess.run(["git", "clone", "source", "destination"])\n'
        _ = allowed.write_text(program)
        _ = (scripts / "test_fixture.py").write_text(program)
        _ = (scripts / "unlisted.py").write_text(program)
        findings = copy_guard.scan_scripts(scripts, allow_list={"production/add_unit.py": "Unit original worktree."})
        self.assertEqual([finding.path.name for finding in findings], ["unlisted.py"])
        findings = copy_guard.scan_scripts(scripts, allow_list={})
        self.assertEqual({finding.path.name for finding in findings}, {"add_unit.py", "unlisted.py"})

    def test_scan_resolves_keyword_variable_and_multiline_argv_without_losing_git_options(self) -> None:
        scripts = self.root / "scripts"
        scripts.mkdir()
        programs = {
            "keyword.py": 'subprocess.run(args=["git", "clone", source, destination])\n',
            "assigned.py": 'argv = ["git", "clone", source, destination]\nsubprocess.run(argv)\n',
            "multiline.py": 'subprocess.run([\n "git", "-C", source,\n "worktree", "add", destination, "HEAD",\n])\n',
            "tuple.py": 'argv = ("git", "-C", source, "worktree", "add", destination)\nsubprocess.check_call(args=argv)\n',
            "concat.py": 'prefix = ["git", "-C", source]\nargv = prefix + ["worktree", "add", destination]\nsubprocess.run(argv)\n',
            "copy.py": f'shutil.copytree(src={str(self.repo)!r}, dst=destination)\n',
            "copy_variable.py": f'source = {str(self.repo)!r}\nshutil.copytree(source, destination)\n',
            "copy_attribute.py": 'shutil.copytree(self.repo, destination)\n',
            "recipe.md": 'Run this:\n```bash\nif true; then git clone source destination; fi\n```\n',
        }
        for name, program in programs.items():
            _ = (scripts / name).write_text(program)
        findings = copy_guard.scan_scripts(scripts, allow_list={})
        self.assertEqual({finding.path.name for finding in findings}, set(programs))

    def test_literal_text_and_safe_expansions_pass_while_nested_operations_are_identified(self) -> None:
        for case in shell_policy_cases():
            with self.subTest(command=case.command):
                outcome = copy_guard.inspect_shell(case.command, self.root)
                if case.operation:
                    self.assertEqual(outcome, copy_guard.ForbiddenOperation(case.operation))
                    self.assertTrue(copy_guard.refusal(case.command, self.root).startswith(case.operation + ":"))
                else:
                    self.assertEqual(outcome, copy_guard.NoForbiddenOperation())
                    self.assertEqual(copy_guard.refusal(case.command, self.root), "")

    def test_shell_script_scan_retains_the_same_literal_and_executable_distinction(self) -> None:
        scripts = self.root / "scripts"
        scripts.mkdir()
        expected: dict[str, str] = {}
        for index, case in enumerate(shell_policy_cases()):
            name = f"case_{index}.sh"
            _ = (scripts / name).write_text(case.command + "\n")
            if case.operation:
                expected[name] = case.operation
        findings = copy_guard.scan_scripts(scripts, allow_list={})
        self.assertEqual({finding.path.name: finding.operation for finding in findings}, expected)

    def test_large_shell_source_is_scanned_through_its_last_command(self) -> None:
        padding = "#" + "x" * shell_syntax.ShellBudget().remaining + "\n"
        script = self.root / "large.sh"
        _ = script.write_text(padding + "git status\n")
        self.assertEqual(copy_guard.scan_scripts(self.root, allow_list={}), [])

        command = padding + "git clone source destination\n"
        _ = script.write_text(command)
        self.assertEqual(copy_guard.scan_scripts(self.root, allow_list={}),
                         [copy_guard.TreeCreation(script, 2, "git clone")])
        self.assertEqual(copy_guard.inspect_shell(command, self.root),
                         copy_guard.UnresolvedOperation("the shell target scan reached its work limit"))

    def test_malformed_syntax_and_unresolved_executables_have_distinct_outcomes(self) -> None:
        for command in ('$unknown a b', '"$(cat command-file)" a b'):
            with self.subTest(command=command):
                self.assertIsInstance(copy_guard.inspect_shell(command, self.root), copy_guard.UnresolvedOperation)
                self.assertTrue(copy_guard.refusal(command, self.root).startswith("unresolved relevant operation:"))

    def test_git_helpers_preserve_context_and_python_bindings_use_call_scope_and_position(self) -> None:
        scripts = self.root / "scripts"
        scripts.mkdir()
        program = '''
import os, subprocess

git(repo, "clone", "--shared", str(repo), str(checkout))
git(repo, "worktree", "add", str(checkout), "HEAD")
git(repo, "show", "clone")
argv = ["git", "clone", "a", "b"]
subprocess.run(args=argv)
argv = ["git", "status"]
subprocess.run(argv)

def forbidden():
    argv = ["git", "-C", repo] + ["worktree", "add", checkout, "HEAD"]
    subprocess.run(argv)

def allowed():
    argv = ["git", "show", "clone"]
    subprocess.run(argv)

subprocess.run("echo '$(git clone a b)'", shell=True)
os.system('echo "$(git clone a b)"')
subprocess.run("git clone a b")  # argv semantics: not a shell program
subprocess.run(["git", "-C", "clone", "status"])
subprocess.run(["git", *unknown])

inherited = ["git", "clone", "a", "b"]
def enclosing():
    subprocess.run(inherited)
    def nested():
        inherited = ["git", "status"]
        subprocess.run(inherited)

def git_at(repository, *arguments):
    return subprocess.run(["git", "-C", str(repository), *arguments])
git_at(repo, "worktree", "add", checkout, "HEAD")
git_at(repo, "show", "clone")
'''
        path = scripts / "operations.py"
        _ = path.write_text(program)
        findings = copy_guard.scan_scripts(scripts, allow_list={})
        detected = {(finding.line, finding.operation) for finding in findings
                    if not finding.operation.startswith("unresolved relevant operation:")}
        lines = cast(Sequence[str], program.splitlines())
        expected = {(lines.index(call) + 1, operation) for call, operation in (
            ('git(repo, "clone", "--shared", str(repo), str(checkout))', "git clone"),
            ('git(repo, "worktree", "add", str(checkout), "HEAD")', "git worktree add"),
            ("subprocess.run(args=argv)", "git clone"),
            ("    subprocess.run(inherited)", "git clone"),
            ('git_at(repo, "worktree", "add", checkout, "HEAD")', "git worktree add"),
            ("    subprocess.run(argv)", "git worktree add"),
            ('os.system(\'echo "$(git clone a b)"\')', "git clone"),
        )}
        self.assertEqual(detected, expected)
        unresolved = [finding for finding in findings if finding.operation.startswith("unresolved relevant operation:")]
        self.assertEqual(len(unresolved), 1)
        self.assertIn("git subcommand", unresolved[0].operation)

    def test_interpreter_argv_payloads_and_python_vectors_share_input_decoding(self) -> None:
        scripts = self.root / "scripts"
        scripts.mkdir()
        expected: dict[str, str] = {}
        for index, (command, operation) in enumerate(argv_policy_cases()):
            with self.subTest(command=command):
                reason = copy_guard.hook_refusal(json.dumps({
                    "tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.root)}))
                self.assertEqual(reason.split(":", 1)[0] if reason else "", operation)
                name = f"invocation_{index}.py"
                _ = (scripts / name).write_text(f"import subprocess\nsubprocess.run({command!r})\n")
                if operation:
                    expected[name] = operation
        findings = copy_guard.scan_scripts(scripts, allow_list={})
        self.assertEqual({finding.path.name: finding.operation for finding in findings}, expected)

    def test_post_block_python_values_retain_vectors_sources_and_sibling_isolation(self) -> None:
        scripts = self.root / "scripts"
        scripts.mkdir()
        expected: dict[str, str] = {}
        for index, (program, operation) in enumerate(python_block_cases()):
            name = f"block_{index}.py"
            _ = (scripts / name).write_text(program)
            if operation:
                expected[name] = operation
        findings = copy_guard.scan_scripts(scripts, allow_list={})
        self.assertEqual({finding.path.name: finding.operation for finding in findings}, expected)

    def test_unresolved_interpreter_input_has_its_specific_category(self) -> None:
        for command, reason in unresolved_policy_cases():
            with self.subTest(command=command):
                self.assertEqual(copy_guard.inspect_shell(command, self.root), copy_guard.UnresolvedOperation(reason))
                for message in (
                    copy_guard.refusal(command, self.root),
                    copy_guard.hook_refusal(json.dumps({
                        "tool_name": "Bash", "tool_input": {"command": ["bash", "-c", command]},
                        "cwd": str(self.root)})),
                    str(copy_guard.TreeCreation(self.root / "unresolved.sh", 1,
                                               "unresolved relevant operation: " + reason)),
                ):
                    self.assertIn(reason, message)
                    self.assertNotIn("copies.py", message)

    def test_recorded_agent_commands_and_semantic_boundaries_have_exact_outcomes(self) -> None:
        launched: set[tuple[str, bool]] = set()
        for case in repair_policy_cases():
            with self.subTest(case=case.name, provenance=case.provenance):
                payload = json.dumps({
                    "tool_name": "Bash", "tool_input": {"command": case.command}, "cwd": str(self.root)})
                if case.provenance in {"generated heredoc inspection", "completed shell inspection"}:
                    launch = (case.provenance, bool(case.expected))
                    if launch not in launched:
                        result = subprocess.run([sys.executable, copy_guard.__file__], input=payload, text=True,
                                                capture_output=True, check=False, timeout=10)
                        launched.add(launch)
                    else:
                        def run_hook() -> None:
                            with tempfile.TemporaryFile() as stream:
                                _ = stream.write(payload.encode("utf-8"))
                                _ = stream.seek(0)
                                _ = os.dup2(stream.fileno(), 0)
                                sys.stdin = open(0, encoding="utf-8", closefd=False)
                                copy_guard.main()

                        result = forked_main(run_hook, [copy_guard.__file__], os.environ.copy(), Path.cwd(), timeout=10)
                    self.assertEqual(result.returncode, 2 if case.expected else 0, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                reason = copy_guard.hook_refusal(payload)
                self.assertEqual(reason.split(": " + copy_guard.REFUSAL, 1)[0] if reason else "", case.expected)
                command = shlex.join(case.command) if isinstance(case.command, list) else case.command
                outcome = copy_guard.inspect_shell(command, self.root)
                expected = (copy_guard.UnresolvedOperation(case.expected.removeprefix("unresolved relevant operation: "))
                            if case.expected.startswith("unresolved relevant operation: ")
                            else copy_guard.ForbiddenOperation(case.expected) if case.expected
                            else copy_guard.NoForbiddenOperation())
                self.assertEqual(outcome, expected)

    def test_semantic_cases_reach_shell_and_python_repository_scanners(self) -> None:
        scripts = self.root / "scripts"
        scripts.mkdir()
        expected: dict[str, str] = {}
        for case in repair_policy_cases():
            if case.expected.startswith("unresolved relevant operation:"):
                continue  # Static abstract interpreter inputs intentionally defer to runtime.
            command = shlex.join(case.command) if isinstance(case.command, list) else case.command
            programs = {case.name + ".sh": command,
                        case.name + ".py": f"import subprocess\nsubprocess.run({case.command!r}"
                        + (')' if isinstance(case.command, list) else ', shell=True)')}
            for name, program in programs.items():
                _ = (scripts / name).write_text(program)
                if case.expected:
                    expected[name] = case.expected
        findings = copy_guard.scan_scripts(scripts, allow_list={})
        self.assertEqual({finding.path.name: finding.operation for finding in findings}, expected)


if __name__ == "__main__":
    _ = unittest.main()
