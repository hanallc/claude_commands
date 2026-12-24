#!/usr/bin/env python3
"""Shared context-window accounting for the context-usage hooks.

Two hooks need the same answer to "how full is this agent's context right now":
`post-tool-use-context-usage.py`, which reports it after every tool call, and
`stop-direct-continue.py`, which refuses to let a unit run end its turn
near the auto-compaction trigger. The measurement lives here so the two can
never drift onto different thresholds.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple, TypedDict, cast

from scripts.agents import pane_record  # noqa: E402
from scripts.lib import autocompact, conf, models_registry  # noqa: E402
from scripts.lib.agent_program import is_claude_process  # noqa: E402
from scripts.usage import rollouts  # noqa: E402

# Auto-compaction does NOT wait for the window. Reconstructed from the 2.1.220
# binary (`Hds`/`Sfo`/`CSe`, still `W9`/`Bye`/`SQo` in 2.1.233), the trigger is
#     min(configured_window, model_context_window)
#         - min(max_output_tokens, 20_000) - 13_000
# so a 200_000 window really compacts at ~167_000. Quoting the window as the
# deadline is what let the first live test sail past the warning entirely.
#
# The 20_000 is exact for every model from Sonnet 4.0 on (max output 32k-64k).
# Only claude-3-5-haiku and claude-3-5-sonnet cap out at 8_192, where this
# over-reserves by ~11_800 and warns that much early -- the safe direction.
OUTPUT_RESERVE_TOKENS = 20_000
PRECOMPUTE_RESERVE_TOKENS = 13_000

# The configured window is clamped to the model's OWN context window before any
# of the above applies. Skipping the clamp is how a hook ends up quoting a
# trigger the CLI will never use: a 258_000 setting on a 200k-context model
# looks like a 225_000 trigger while compaction actually fires at 167_000.
#
# Which models have which window is registry data, not code: the
# `[claude.context]` section of models.conf lists each family with the version
# its 1M window starts at, plus a `default`. This module only parses model ids
# and applies those rows. An exact-id table once lived here, listed
# `claude-fable-5`, and missed `claude-fable-5-1`: the hook quoted a 167k
# trigger on a 1M model and a live unit run stalled at "100% full" with
# over 800k tokens of headroom.
CONTEXT_SECTION = "claude.context"

# Used only when the registry itself cannot be read. The small window warns
# early, and warning early costs a sentence while warning late costs the handoff.
FALLBACK_CONTEXT_TOKENS = 200_000

# Marks a transcript line that copies the already-billed system prompt.
PROMPT_SNAPSHOT_MARKER = '"type":"prompt_snapshot"'

# What an explicit `[1m]` suffix on a model id means to the CLI. Suffix
# semantics, not a model listing, so it stays in code.
SUFFIX_1M_TOKENS = 1_000_000

# `claude-<family>-<major>[-<minor>]`, the id form every model from Claude 4 on
# uses. Legacy ids put the version first (`claude-3-5-haiku`); the registry
# lists none of those, and not matching them is what sends them to the default.
MODEL_ID = re.compile(r"^claude-(?P<family>[a-z]+)-(?P<major>\d+)(?:-(?P<minor>\d+))?$")

# How far ahead of that trigger to start asking for a handoff doc. Deliberately
# a fixed count, not a fraction of the window: it covers two absolute costs --
# residual estimate lag and the tokens to write the doc -- neither of which
# scales with window size, so a proportional margin would shrink headroom exactly
# on the small windows where it is tightest.
#
# The margin covers the residual lag plus the cost of writing the doc. With the
# pending-bytes correction below, ordinary turns land within ~1k; the rare
# >30k-token jump still trails by ~13k, which this absorbs. A p05 jump (~41k)
# can still overshoot -- accepted, since covering it means warning near 60%.
HANDOFF_MARGIN_TOKENS = 25_000

# How far ahead of the handoff threshold the hook breaks silence. Below this it
# says nothing at all. A running count with no instruction attached is not free:
# three sessions read a bare "67%" off the always-on line and invented their own
# ~150k handoff rule from it, 50k before anything asked them to. The lead is one
# more handoff margin, so the notice band is exactly as wide as the margin it
# precedes and scales with the window the same way.
NOTICE_LEAD_TOKENS = HANDOFF_MARGIN_TOKENS

# Task statuses that mean the work will still wake this session. The Stop
# payload documents its array as in-flight only, so this is a belt-and-braces
# filter against a future status that means "finished, retained for display" --
# counting one of those as live would block a stop that is genuinely final.
DEAD_TASK_STATUSES = frozenset(
    {"completed", "complete", "done", "failed", "error", "cancelled", "canceled", "killed"}
)

# Divisor turning bytes of not-yet-billed transcript into a token estimate.
# Measured across ~20k real turns: median 4.23 bytes/token, p25 2.63. Deliberately
# below the median so the estimate errs high -- warning early costs a sentence,
# warning late costs the handoff entirely.
PENDING_BYTES_PER_TOKEN = 3.0

# Same idea for the just-landed tool result, but a smaller divisor: the payload
# holds the raw result, while what reaches the context is the formatted version
# (line-number prefixes, JSON escaping, truncation notices, system reminders).
# Measured on a 1,388-line source read: 48,622 payload bytes became 109,632
# transcript bytes, a 2.2x expansion. Reusing 3.0 credited 16k of a 36.5k read.
RESPONSE_BYTES_PER_TOKEN = 1.5

# Mutating tools break the payload-size-tracks-context assumption entirely: an
# Edit's tool_response embeds the whole original file, while the context only
# receives a patch-sized confirmation snippet. A 560KB Edit payload on an 83k
# context once estimated 458k and fired the compaction escalation at 32% full.
# For these tools only the structuredPatch approximates what actually lands.
MUTATING_TOOLS = frozenset({"Edit", "MultiEdit", "Write", "NotebookEdit"})

# The CLI truncates any single tool result before it enters the context, so no
# response can contribute more than roughly this many tokens no matter how
# large the payload was. Backstop for payload shapes not special-cased above.
RESPONSE_TOKENS_CAP = 25_000

# Pasted images sit in the transcript as base64 blobs, but they do not bill
# like text: a full-screen image costs ~1,600 tokens while its megabyte of
# base64 divided by 3 bytes/token would claim ~350k. Runs this long can only
# be embedded media, so each one is counted as a flat image-sized cost.
BASE64_RUN = re.compile(r"[A-Za-z0-9+/=]{4096,}")
IMAGE_TOKENS = 1_600

# Maximum bytes for the retry scan.
TAIL_BYTES_RETRY = 4 * 1024 * 1024

# A compaction writes two adjacent entries: a `system` record carrying
# `compactMetadata` and the `user` record holding the summary itself. Either one
# marks the point where the previous context stopped existing, and the backward
# scan below must not cross it -- see `latest_reading`.
COMPACT_MARKERS = ('"compactMetadata"', '"isCompactSummary"')
# A Codex rollout records its usage and its compactions in these rows.
CODEX_MARKERS = ('"token_count"', '"compacted"', '"contextCompaction"')


class Usage(TypedDict, total=False):
    input_tokens: int
    cache_creation_input_tokens: int
    cache_read_input_tokens: int
    output_tokens: int


class Message(TypedDict, total=False):
    usage: Usage
    model: str


class TranscriptEntry(TypedDict, total=False):
    type: str
    isSidechain: bool
    message: Message


class BackgroundTask(TypedDict, total=False):
    """One entry of the Stop payload's `background_tasks` array.

    Only `status` is read here; the rest are carried so a caller can say what
    the session is actually waiting on.
    """

    id: str
    type: str
    status: str
    description: str
    agent_type: str


class HookInput(TypedDict, total=False):
    session_id: str
    transcript_path: str
    hook_event_name: str
    tool_name: str
    # The result the tool just produced. Typed `object` rather than a concrete
    # shape because every tool returns something different; it is only ever
    # measured, never inspected.
    tool_response: object
    # Present only when the hook fires inside a subagent.
    agent_id: str
    agent_type: str
    # Stop only: true when this turn exists because a previous Stop hook
    # blocked. Blocking again would wedge the agent in a loop.
    stop_hook_active: bool
    # Stop only: background work registered in this session that is still
    # running, pending, or backgrounded. This is what separates "the session is
    # finished" from "the session is parked until something wakes it", and the
    # CLI documents it as empty rather than absent when nothing is in flight.
    # Optional in the schema, so absence means unknown, never idle.
    background_tasks: list[BackgroundTask]


class Settings(TypedDict, total=False):
    autoCompactWindow: int
    autoCompactEnabled: bool


class Reading(TypedDict):
    tokens: int
    pending_bytes: int
    is_sidechain: bool
    # Whatever produced the turn we measured -- a subagent's transcript names its
    # own model, which is how a haiku subagent gets a 200k clamp while the main
    # thread keeps 1M.
    model: str | None
    # A Codex rollout records the context window and not the model of each request.
    window: int | None


class Measurement(TypedDict):
    tokens: int
    model: str | None
    window: int | None


def parse_window(text: str) -> int | None:
    """Parse `200k` / `200000` / `200` (shorthand for 200k) into tokens."""
    value = text.strip().lower()
    if not value:
        return None
    multiplier = 1
    if value.endswith("k"):
        multiplier, value = 1_000, value[:-1]
    elif value.endswith("m"):
        multiplier, value = 1_000_000, value[:-1]
    try:
        number = int(float(value) * multiplier)
    except (ValueError, OverflowError):
        return None
    # Bare small numbers are the CLI's k-shorthand ("200" means 200k).
    if multiplier == 1 and number < 10_000:
        number *= 1_000
    return number if number > 0 else None


def normalize_model(model: str) -> str:
    """Strip the decorations a transcript model id can carry.

    Covers the `[1m]` suffix, provider prefixes (`us.anthropic.claude-opus-5`),
    Bedrock version tails (`-v1:0`) and dated ids (`claude-haiku-4-5-20251001`).
    """
    name = re.sub(r"\[1m\]", "", model.strip().lower())
    name = name.rsplit(".", 1)[-1]
    name = re.sub(r"-v\d+(:\d+)?$", "", name)
    return re.sub(r"-\d{8}$", "", name)


class ContextRule(TypedDict):
    floor: tuple[int, int]
    window: int


def parse_version(text: str) -> tuple[int, int] | None:
    """Parse `4.7` / `5` into `(major, minor)`."""
    major, _, minor = text.strip().partition(".")
    try:
        return int(major), int(minor or 0)
    except ValueError:
        return None


def read_context_rules() -> tuple[int, dict[str, ContextRule]]:
    """Read context windows through the shared registry parser.

    Invalid context values are skipped so the hook can continue.
    """
    path = models_registry.registry_path()
    try:
        text = models_registry.registry_text(path)
    except OSError:
        # A removed override uses the shared default registry.
        try:
            text = models_registry.registry_text(models_registry.DEFAULT_PATH)
        except OSError:
            return FALLBACK_CONTEXT_TOKENS, {}
    default = FALLBACK_CONTEXT_TOKENS
    rules: dict[str, ContextRule] = {}
    section = models_registry.parse_registry(text).get(CONTEXT_SECTION, {})
    for key, value in section.items():
        if key == "default":
            parsed_default = parse_window(value)
            if parsed_default is not None:
                default = parsed_default
            continue
        version_text, has_window, window_text = value.partition(":")
        window = parse_window(window_text) if has_window else None
        floor = parse_version(version_text)
        if window is None or floor is None:
            continue
        rules[key] = {"floor": floor, "window": window}
    return default, rules


def model_context_window(model: str | None) -> int:
    """The model's own context window, as the CLI resolves it.

    Assumes a first-party account -- on Bedrock/Vertex the CLI consults
    `native_1m_3p` per provider, which a hook cannot see. It also cannot see the
    account-level 1M credit gate (`longContext1mCreditsBlocked`), so a blocked
    account is reported at the registry's window and warns late.
    """
    default, rules = read_context_rules()
    if os.environ.get("CLAUDE_CODE_DISABLE_1M_CONTEXT"):
        return default
    if model is None:
        return default
    if "[1m]" in model.lower():
        return SUFFIX_1M_TOKENS
    parsed = MODEL_ID.match(normalize_model(model))
    if parsed is None:
        return default
    rule = rules.get(parsed["family"])
    if rule is None:
        return default
    version = (int(parsed["major"]), int(parsed["minor"] or 0))
    return rule["window"] if version >= rule["floor"] else default


def auto_compact_window(model: str | None = None, *, pid: int | None = None,
                        recorded: int | None = None) -> int | None:
    """Effective auto-compact window for `model`.

    The session's `--autocompact` wins over the env override, which wins over settings.json.
    The result is clamped to the model's own context window exactly as the CLI clamps it.
    `recorded` is the context window from a Codex rollout. It replaces the model lookup.
    """
    configured = configured_window(pid=pid)
    if configured is None:
        return None
    return min(configured, recorded or model_context_window(model))


def read_settings() -> Settings:
    """`~/.claude/settings.json`, or an empty mapping when it cannot be read."""
    settings_path = Path.home() / ".claude" / "settings.json"
    try:
        return cast(Settings, json.loads(settings_path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


# Allow the hook dispatcher, its child, and shell wrappers between the hook and Claude.
ANCESTOR_LIMIT = 6


class ProcessRow(NamedTuple):
    parent: int
    arguments: list[str]


ProcessRead = Callable[[int], ProcessRow | None]


def _process(pid: int) -> ProcessRow | None:
    try:
        return ProcessRow(pane_record.process_parent(pid), pane_record.process_arguments(pid))
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def _process_reader() -> ProcessRead:
    if sys.platform != "darwin":
        return _process
    try:
        listing = subprocess.run([os.environ.get("HERDR_PS", "ps"), "-axww", "-o", "pid=,ppid=,args="],
                                 capture_output=True, text=True, errors="replace", check=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        listing = ""
    parents: dict[int, int] = {}
    for line in listing.splitlines():
        fields = line.split(None, 2)
        if len(fields) >= 2 and fields[0].isdigit() and fields[1].isdigit():
            parents[int(fields[0])] = int(fields[1])

    def read(pid: int) -> ProcessRow | None:
        if pid not in parents:
            return None
        try:
            # Use the kernel argument reader to preserve spaces in each argument.
            return ProcessRow(parents[pid], pane_record.process_arguments(pid))
        except (OSError, ValueError, IndexError):
            return None

    return read


def launched_window(processes: ProcessRead, start: int) -> int | None:
    """The `--autocompact` window of the nearest Claude process at or above `start`, or None.

    None when no Claude process is near, or when it runs without the option or with `auto`.
    """
    pid = start
    for _ in range(ANCESTOR_LIMIT):
        row = processes(pid)
        if row is None:
            return None
        if is_claude_process(row.arguments):
            value = pane_record.parse_claude_arguments(row.arguments).value(frozenset({"--autocompact"}))
            if not value or value == autocompact.AUTO:
                return None
            try:
                return parse_window(autocompact.checked(value))
            except autocompact.BadAutocompact:
                return None
        if row.parent <= 1:
            return None
        pid = row.parent
    return None


def configured_window(*, pid: int | None = None) -> int | None:
    """The raw configured window, before the model clamp.

    Check Claude at or above the given PID, or above this hook.
    Then check `CLAUDE_CODE_AUTO_COMPACT_WINDOW` and settings.json.
    """
    launched = launched_window(_process_reader(), os.getppid() if pid is None else pid)
    if launched is not None:
        return launched
    from_env = os.environ.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW")
    if from_env:
        parsed = parse_window(from_env)
        if parsed is not None:
            return parsed
    window = read_settings().get("autoCompactWindow")
    return window if isinstance(window, int) and window > 0 else None


def trigger_tokens(window: int) -> int:
    """Token count at which auto-compaction actually fires."""
    return max(0, window - OUTPUT_RESERVE_TOKENS - PRECOMPUTE_RESERVE_TOKENS)


def handoff_threshold(window: int) -> int:
    """Token count at which the agent should be writing a handoff doc."""
    return max(0, trigger_tokens(window) - HANDOFF_MARGIN_TOKENS)


def notice_threshold(window: int) -> int:
    """Token count at which the hook starts reporting usage at all."""
    return max(0, handoff_threshold(window) - NOTICE_LEAD_TOKENS)


def pending_background_tasks(payload: HookInput) -> list[BackgroundTask]:
    """In-flight background work from a Stop payload.

    An empty list means the CLI reported nothing in flight *or* did not report
    at all; the caller cannot distinguish idle-waiting from finished in either
    case, and both answer the same way -- do not claim the session is waiting.
    """
    tasks = payload.get("background_tasks")
    if not isinstance(tasks, list):
        return []
    return [task for task in tasks if task.get("status", "").lower() not in DEAD_TASK_STATUSES]


def resolve_transcript(payload: HookInput) -> Path | None:
    """The transcript belonging to the agent that just ran a tool.

    Subagents get their own file under `<session-dir>/subagents/`, but the
    hook payload's `transcript_path` always points at the main session
    transcript. Reading that from inside a subagent would report the main
    thread's usage, so a subagent with no transcript yet stays silent rather
    than quoting a number that isn't its own.
    """
    transcript = payload.get("transcript_path")
    if not transcript:
        return None
    main = Path(transcript)
    agent_id = payload.get("agent_id")
    if agent_id:
        own = main.with_suffix("") / "subagents" / f"agent-{agent_id}.jsonl"
        return own if own.is_file() else None
    return main if main.is_file() else None


def read_tail(path: Path, size: int) -> list[str]:
    """Return complete lines from the last `size` bytes of a file."""
    with path.open("rb") as handle:
        _ = handle.seek(0, os.SEEK_END)
        end = handle.tell()
        start = max(0, end - size)
        _ = handle.seek(start)
        chunk = handle.read(end - start)
    lines = chunk.decode("utf-8", errors="replace").splitlines()
    # The first line is probably truncated unless we read from byte 0.
    return lines if start == 0 else lines[1:]


def pending_line_bytes(text: str) -> int:
    """A pending line's contribution, with base64 media priced as images.

    A `prompt_snapshot` line is a transcript-only copy of the system prompt and
    tool list, already billed, so it contributes nothing. Counting it put a
    worker at 135,812 tokens while its next request billed 86,392 (2026-10-06).
    """
    if PROMPT_SNAPSHOT_MARKER in text:
        return 0
    if len(text) < 4096:
        return len(text) + 1
    stripped, images = BASE64_RUN.subn("", text)
    return len(stripped) + 1 + images * IMAGE_TOKENS * int(PENDING_BYTES_PER_TOKEN)


def codex_reading(record: rollouts.RolloutRecordJson) -> Reading | None:
    """Read the context size from a Codex `token_count` row.

    Codex writes the row after the reply, so the count includes the output tokens.
    At Stop, no later row adds to the count.
    """
    usage = rollouts.token_usage(record)
    tokens = usage.uncached_input + usage.cached_input + usage.output if usage is not None else 0
    if tokens <= 0:
        return None
    window = rollouts.payload_of(record).get("info", {}).get("model_context_window")
    return {"tokens": tokens, "pending_bytes": 0, "is_sidechain": False, "model": None, "window": window}


def latest_reading(path: Path, configuration: conf.ConfigRead) -> Reading | None:
    """Tokens in the context window as of the most recent assistant turn.

    Usage records only exist for turns that have already been sent, so the raw
    number lags by one: the tool results that just landed are in the context but
    are not counted anywhere until the next request. `pending_bytes` measures
    that gap -- everything written to the transcript after the newest assistant
    turn -- so the caller can add it back in.

    Returns None on the first tool call after a compaction. That one-turn lag is
    normally harmless, but across a compaction boundary the previous turn belongs
    to a context that no longer exists, and the scan would keep walking back into
    it: a live session read 194,099 tokens off a turn the compaction had already
    discarded, then added the summary itself as `pending_bytes` on top, and
    reported 219,231 against a 225,000 trigger while the real count was 60,335.
    The agent stopped work to write a handoff doc it did not need.

    `compactMetadata.postTokens` is not the fix -- it counts only the surviving
    conversation (13,444 in that session) and misses the system prompt, tools,
    and project files that reload with it, which is the direction this file
    refuses to err in everywhere else. Staying silent costs exactly one tool
    call, because the next assistant turn writes a real post-compaction record.
    """
    try:
        scan_sizes = (configuration.whole("transcript.tail_bytes"), TAIL_BYTES_RETRY)
    except conf.Unusable:
        scan_sizes = (TAIL_BYTES_RETRY,)
    for size in scan_sizes:
        lines = read_tail(path, size)
        for offset, line in enumerate(reversed(lines)):
            if any(marker in line for marker in COMPACT_MARKERS):
                return None
            if any(marker in line for marker in CODEX_MARKERS) and (record := rollouts.decode_rollout(line)):
                if rollouts.is_compaction(record):
                    return None
                if (reading := codex_reading(record)) is not None:
                    return reading
            if '"usage"' not in line or '"assistant"' not in line:
                continue
            try:
                entry = cast(TranscriptEntry, json.loads(line))
            except ValueError:
                continue
            if entry.get("type") != "assistant":
                continue
            message = entry.get("message")
            if message is None:
                continue
            usage = message.get("usage")
            if usage is None:
                continue
            tokens = (
                usage.get("input_tokens", 0)
                + usage.get("cache_creation_input_tokens", 0)
                + usage.get("cache_read_input_tokens", 0)
            )
            if tokens <= 0:
                continue
            after = lines[len(lines) - offset :]
            return {
                "tokens": tokens,
                "pending_bytes": sum(pending_line_bytes(text) for text in after),
                "is_sidechain": entry.get("isSidechain", False),
                "model": message.get("model"),
                "window": None,
            }
    return None


def response_bytes(payload: HookInput) -> int:
    """Size of the tool result that just landed.

    PostToolUse runs before the result reaches the transcript, so it appears
    neither in the usage record nor in `pending_bytes`. Measuring it here is
    what keeps one large read from going unnoticed until the next tool call.

    Stop carries no tool result, so this returns 0 there.
    """
    response = payload.get("tool_response")
    if response is None:
        return 0
    if payload.get("tool_name") in MUTATING_TOOLS:
        if not isinstance(response, dict):
            return 0
        patch = cast(dict[str, object], response).get("structuredPatch")
        return 0 if patch is None else len(json.dumps(patch, default=str))
    return len(json.dumps(response, default=str))


def estimate_tokens(reading: Reading, response: int) -> int:
    """Billed tokens plus the two corrections for what has not been billed yet."""
    response_tokens = min(int(response / RESPONSE_BYTES_PER_TOKEN), RESPONSE_TOKENS_CAP)
    return (
        reading["tokens"]
        + int(reading["pending_bytes"] / PENDING_BYTES_PER_TOKEN)
        + response_tokens
    )


def measure(payload: HookInput) -> Measurement | None:
    """Current context usage for the agent this hook fired in, or None.

    Carries the model along: the window this count should be judged against
    depends on it, and only the transcript knows which model was in play.
    """
    transcript = resolve_transcript(payload)
    if transcript is None:
        return None
    reading = latest_reading(transcript, conf.read("context_usage"))
    if reading is None:
        return None
    return {
        "tokens": estimate_tokens(reading, response_bytes(payload)),
        "model": reading["model"],
        "window": reading["window"],
    }
