#!/usr/bin/env python3
"""After Claude edits a Python file, type check it with basedpyright and report the result."""

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import signal
import sys
import subprocess
import shutil
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TypedDict, NotRequired, cast

# A config file in an ancestor directory means the file belongs to a real Python
# project. Without one, basedpyright falls back to its default strictness and
# buries a throwaway script in reportAny/reportUnknown noise.
PROJECT_CONFIG_FILES: tuple[str, ...] = ('pyproject.toml', 'pyrightconfig.json', 'setup.cfg', 'setup.py')

# Session scratchpads and temp dirs hold disposable scripts, not maintained code.
TEMP_ROOTS: tuple[str, ...] = ('/tmp', '/private/tmp', '/var/folders', '/private/var/folders')

CHECK_TIME_LIMIT_SECONDS = 10

# basedpyright exits 0 for a clean file and 1 for errors or warnings.
CHECKED_EXIT_CODES = (0, 1)
FAULT_EXIT_CODES = {2: ' (fatal error)', 3: ' (config error)', 4: ' (wrong arguments)'}

@dataclass(frozen=True)
class CheckResult:
    """The findings of a check that analyzed the file."""
    error_count: int
    warning_count: int
    error_lines: tuple[str, ...]
    warning_lines: tuple[str, ...]
    hidden_warning_count: int = 0

@dataclass(frozen=True)
class NotChecked:
    """The reason why no check result exists."""
    reason: str

class Range(TypedDict):
    start: dict[str, int]  # {line: int, character: int}
    end: dict[str, int]    # {line: int, character: int}

class Diagnostic(TypedDict):
    file: str
    severity: str  # "error" | "warning" | "information"
    message: str
    range: NotRequired[Range]  # absent when the diagnostic is about the whole file
    rule: NotRequired[str]

class Summary(TypedDict):
    filesAnalyzed: object  # parse_basedpyright_output checks that the three counts are integers
    errorCount: object
    warningCount: object
    informationCount: int
    timeInSec: float

class BasedpyrightOutput(TypedDict):
    version: str
    time: str
    generalDiagnostics: list[Diagnostic]
    summary: Summary

class ToolInput(TypedDict):
    file_path: NotRequired[str]
    content: NotRequired[str]
    old_string: NotRequired[str]
    new_string: NotRequired[str]

class ToolResponse(TypedDict):
    filePath: NotRequired[str]
    success: NotRequired[bool]

class HookInput(TypedDict):
    session_id: str
    transcript_path: str
    cwd: str
    hook_event_name: str
    tool_name: str
    tool_input: ToolInput
    tool_response: ToolResponse

def get_file_path(hook_input: HookInput) -> str:
    """Extract file path from hook input data."""
    # Try tool_input first
    if 'file_path' in hook_input['tool_input']:
        return hook_input['tool_input']['file_path']

    # Try tool_response as fallback
    if 'filePath' in hook_input['tool_response']:
        return hook_input['tool_response']['filePath']

    return ""

def find_basedpyright() -> str | None:
    """Find basedpyright executable path."""
    # Try system PATH first
    path = shutil.which('basedpyright')
    if path:
        return path

    # Try local installation
    home_path = Path.home() / '.local' / 'bin' / 'basedpyright'
    if home_path.exists():
        return str(home_path)

    return None

def is_scratchpad(file_path: Path) -> bool:
    """True for disposable scripts — session scratchpads and temp directories."""
    if 'scratchpad' in file_path.parts:
        return True

    roots = list(TEMP_ROOTS)
    tmpdir = os.environ.get('TMPDIR')
    if tmpdir:
        roots.append(tmpdir.rstrip('/'))

    text = str(file_path)
    return any(text.startswith(root + '/') for root in roots)

def find_project_root(file_path: Path) -> Path | None:
    """Nearest ancestor holding a Python project config, or None if unconfigured."""
    for parent in file_path.parents:
        if any((parent / name).exists() for name in PROJECT_CONFIG_FILES):
            return parent
    return None

def build_hold_in_force() -> bool:
    """True while a holder file exists for this machine, also for the session that owns the hold."""
    from scripts.build_hold.shared_state_defaults import has_holder_file, holder_directory

    try:
        return has_holder_file(holder_directory())
    except OSError:
        # Start the check. If a hold then stops it, the hook says "not checked".
        return False

def stderr_detail(stderr: str) -> str:
    """The first line of text, in the form that follows a reason."""
    text = stderr.strip()
    return f": {text.splitlines()[0]}" if text else ""

def exit_reason(exit_code: int, stderr: str) -> str:
    """Tell why basedpyright ended without a check result."""
    # A shell wrapper exits with 128 + signal. The installed Python wrapper calls
    # sys.exit(-signal), which gives 256 - signal. 255 is also a usual error code.
    if exit_code < 0:
        number = -exit_code
    elif 128 < exit_code < 255:
        number = exit_code - 128 if exit_code <= 192 else 256 - exit_code
    else:
        number = 0
    try:
        return f"{signal.Signals(number).name} stopped basedpyright"
    except ValueError:
        return f"basedpyright ended with exit code {exit_code}{FAULT_EXIT_CODES.get(exit_code, '')}{stderr_detail(stderr)}"

def parse_basedpyright_output(output_json: str) -> CheckResult | NotChecked:
    """Read the counts and the diagnostics from the basedpyright JSON output."""
    try:
        output = cast(BasedpyrightOutput, json.loads(output_json))
    except json.JSONDecodeError:
        return NotChecked("the basedpyright output is not JSON")
    try:
        summary = output['summary']
        file_count, error_count, warning_count = summary['filesAnalyzed'], summary['errorCount'], summary['warningCount']
    except (KeyError, TypeError):
        return NotChecked("the basedpyright output has no valid summary")
    if not (isinstance(file_count, int) and isinstance(error_count, int) and isinstance(warning_count, int)):
        return NotChecked("the basedpyright output has no valid summary")
    if file_count < 1:
        return NotChecked("basedpyright analyzed no file")

    error_lines: list[str] = []
    warning_lines: list[str] = []

    for diag in output['generalDiagnostics']:
        file_base = Path(diag['file']).name
        location = f"{file_base}:{diag['range']['start']['line']}" if 'range' in diag else file_base
        message = diag['message']
        line_text = f"  {location}: {message}"

        if diag['severity'] == 'error':
            error_lines.append(f"❌ {line_text}")
        elif diag['severity'] == 'warning':
            warning_lines.append(f"⚠️ {line_text}")

    return CheckResult(error_count, warning_count, tuple(error_lines), tuple(warning_lines))

def check_file(target: Path) -> CheckResult | NotChecked:
    """Run basedpyright for one file, but not during a build hold.

    basedpyright starts a node program. The two run in one process group, which stops
    at the time limit and also when a signal ends this hook.
    """
    if build_hold_in_force():
        return NotChecked("build hold")

    basedpyright_path = find_basedpyright()
    if not basedpyright_path:
        return NotChecked("basedpyright is not installed")

    # Run from the project root so its config is picked up; fall back to the
    # file's own directory, where only the interpreter version is assumed.
    project_root = find_project_root(target)
    command = [basedpyright_path]
    if project_root:
        cwd = project_root
        command.append(str(target))
    else:
        cwd = target.parent
        command.extend(['--pythonversion', f'{sys.version_info.major}.{sys.version_info.minor}', target.name])
    command.append('--outputjson')

    # Most calls of this hook start no check, so only a check pays for these imports.
    from scripts.lib.cancellation import deferred_stops, exit_on_signal
    from scripts.lib.process_group import run_process_group

    try:
        with exit_on_signal(), deferred_stops():
            process = run_process_group(command, timeout=CHECK_TIME_LIMIT_SECONDS, cwd=str(cwd))
    except subprocess.TimeoutExpired:
        return NotChecked(f"basedpyright did not end in {CHECK_TIME_LIMIT_SECONDS} seconds")
    except OSError as error:
        return NotChecked(f"basedpyright did not start ({error})")

    if process.returncode not in CHECKED_EXIT_CODES:
        return NotChecked(exit_reason(process.returncode, process.stderr))
    if not process.stdout.strip():
        return NotChecked(f"basedpyright gave no output (exit code {process.returncode}){stderr_detail(process.stderr)}")

    result = parse_basedpyright_output(process.stdout)
    # Unconfigured directories run at default strictness, so their warnings
    # are noise about a project that was never set up. Errors still report.
    if isinstance(result, CheckResult) and not project_root:
        return replace(result, warning_count=0, warning_lines=(), hidden_warning_count=result.warning_count)
    return result

def hook_response(message: str, context: str) -> dict[str, object]:
    """Show the message to the user and give the context to the agent."""
    return {
        "systemMessage": message,
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": context
        }
    }

def not_checked_response(outcome: NotChecked, target: Path) -> dict[str, object]:
    message = f"🐍 not checked: {outcome.reason}"
    return hook_response(message, f"{message}\nFile: {target}")

def check_response(result: CheckResult) -> dict[str, object]:
    if result.error_count == 0 and result.warning_count == 0:
        hidden = result.hidden_warning_count
        suffix = f" ({hidden} unconfigured warning(s) hidden)" if hidden else ""
        return {"systemMessage": f"✅ basedpyright passed{suffix}"}

    if result.error_count == 0:
        message = f"⚠️ basedpyright passed with {result.warning_count} warning(s)"
        totals = f"{result.warning_count} warnings"
    else:
        message = "💥 basedpyright failed"
        totals = f"{result.error_count} errors, {result.warning_count} warnings"
    return hook_response(message, "\n" + "\n".join((*result.error_lines, *result.warning_lines, totals)) + "\n")

def main() -> None:
    """Main hook logic."""
    try:
        file_path = get_file_path(cast(HookInput, json.load(sys.stdin)))
        # Disposable scripts get no type-check gate at all
        needs_check = file_path.endswith('.py') and not is_scratchpad(Path(file_path))
    except Exception:
        needs_check, file_path = False, ""

    if not needs_check:
        print(json.dumps({"continue": True}))
        return

    target = Path(file_path)
    try:
        outcome = check_file(target)
    except Exception as error:
        outcome = NotChecked(f"the hook had an error ({type(error).__name__}: {error})")

    response = not_checked_response(outcome, target) if isinstance(outcome, NotChecked) else check_response(outcome)
    print(json.dumps(response))

if __name__ == "__main__":
    main()
