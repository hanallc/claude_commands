#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Frame Hana's camera on a known view over BRP and save a timed screenshot."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from functools import partial

import argparse
from collections.abc import Callable, Generator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time as local_time, timezone
from difflib import get_close_matches
from enum import StrEnum
from functools import cache, cached_property
import http.client
import json
import math
import os
from pathlib import Path
import plistlib
import re
import shlex
import secrets
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
from threading import current_thread, main_thread
import time
import tomllib
from types import FrameType
from typing import IO, Literal, NamedTuple, NoReturn, NotRequired, TypedDict, cast, override
from xml.parsers.expat import ExpatError

from scripts.alerts import switch
from scripts.lib import build_folders
from scripts.lib import cancellation, conf, file_lock, process_group, process_start, process_stop, scratch
from scripts.lib.conf import UseConfiguredValue
from scripts.lib.process_failure import failure_detail
from scripts.notify import push_texts

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
STRIP_SCENE_TOOL = Path("scripts/hana_shot/strip_scene.py")
SCENE_HELP = (
    "Start Hana with a copy of scene.hana.ron and the adjacent toolbox. "
    "Remove cameras and the entire outermost assembly that owns each camera. "
    "Keep other Screens, even those without Capture or Output members. "
    "Disconnect Screen Capture and Output members before switching them off and clearing their devices and targets. "
    "Remove Screen Capture and Output tools outside Screens with their descendants and cables."
)
# Hana writes these when it replaces a saved scene instead of loading it.
SCENE_LOST_MARKERS = ("Created Screen", "SavedReferencesDropped")
# The startup warm-up creates each tool kind and logs its result under this target, so its lines are not scene loss.
WARMUP_LOG_TARGET = "hana::run_log_only"
# Wakes the remote display and holds it until the run closes this shell's stdin; -t ends it if that never comes.

ORBIT_CAM = "hana_lagrange::orbit_cam::OrbitCam"
EDITOR_CAMERA = "hana::camera::editor_camera::EditorCamera"
GLOBAL_TRANSFORM = "bevy_transform::components::global_transform::GlobalTransform"
CAMERA = "bevy_camera::camera::Camera"
AABB = "bevy_camera::primitives::Aabb"
PICKABLE = "bevy_picking::Pickable"
RAY_CAST_BACKFACES = "bevy_picking::mesh_picking::ray_cast::RayCastBackfaces"
CHILD_OF = "bevy_ecs::hierarchy::ChildOf"
SELECTED = "hana::movable::state::Selected"
DRAWN_BY_SHOW = "hana_mimesis_tools::show::DrawnByShow"
NAME = "bevy_ecs::name::Name"
VIEW_VISIBILITY = "bevy_camera::visibility::ViewVisibility"
INHERITED_VISIBILITY = "bevy_camera::visibility::InheritedVisibility"
VISIBILITY = "bevy_camera::visibility::Visibility"
TOOLTIPS = "hana_diegetic::widgets::tooltip::controller::Tooltips"
OUTSIDE_FIT_BOUNDS = "hana_lagrange::fit::target::OutsideFitBounds"
SWITCH_SLIDER = "hana_catalyst::switch::SwitchSlider"
TOOL_PREFIX = "hana_catalyst::identity::Tool<"
WINDOW = "bevy_window::window::Window"
PRIMARY_WINDOW = "bevy_window::window::PrimaryWindow"
ANIMATE_TO_FIT = "hana_lagrange::fit::triggers::animate::AnimateToFit"
ZOOM_TO_TARGET = "hana::camera::zoom_to_target::ZoomToTarget"
FOCUS_TARGET_COMMAND = "camera::focus_target"
RESET_HOME_COMMAND = "camera::reset_home"
CAMERA_SETTINGS = "hana::camera::settings::CameraSettings"
HOME_DURATION = ".home.animation_duration_milliseconds"
READY_LOG_LINE = "scene revealed"

MODES = ("fit", "pose", "hana-frame", "home")
FACES = ("+x", "-x", "+y", "-y", "+z", "-z")
CROPS = ("entity", "none")
SELECTOR = re.compile(r"(name|marker|tool|entity):(.+)")
SELECTOR_SCOPE = re.compile(r"/(?=(?:name|marker|tool|entity):)")
TOOL_INDEX = re.compile(r"(.+)#(-?[1-9][0-9]*)")
WINDOW_SIZE = re.compile(r"([1-9][0-9]{1,4})x([1-9][0-9]{1,4})")
VIEW_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
LABEL_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
VIEW_KEYS = (
    "target", "mode", "face", "yaw", "pitch", "margin", "focus", "radius", "crop",
    "padding", "window", "setup", "settle", "note", "verified",
)
VIEWS_HEADER = """\
# Known Hana camera views for hana_shot (~/.claude/scripts/hana_shot/hana_shot.py).
# `hana_shot.py views add` writes a view; `views check` stamps `verified` on a pass.
# Prefer fit views: they follow their target. Selectors: name:, marker:, tool:<Kind>[#n or #-n].
# face = "+z" faces the target's local +z side; replaces world yaw/pitch in fit or pose.
"""


class Refused(Exception):
    """A request the script will not run; exit 2."""


class Failure(Exception):
    """A request that ran and could not finish; exit 1."""


def next_step(action: str) -> str:
    return f"; next step: {action}"


class CaptureTimeout(Exception):
    """A screenshot that never answered; exit 3, and never resend it."""


class CaptureTerminated(SystemExit):
    """End a capture after SIGTERM and run its cleanup."""

    def __init__(self, signum: int) -> None:
        self.status: int = 128 + signum
        super().__init__(self.status)


def terminate_capture(signum: int, _frame: FrameType | None) -> None:
    _ = signal.signal(signal.SIGTERM, lambda _signum, _frame: None)
    cancellation.stop(CaptureTerminated(signum))


class BrpCallError(Failure):
    """A JSON-RPC error answer from Hana."""

    def __init__(self, method: str, code: int, message: str) -> None:
        super().__init__(f"{method} failed ({code}): {message}")
        self.code: int = code
        self.message: str = message


class HoverDeadlineExpired(Failure):
    """The one --hover deadline passed before the help was ready."""


class RpcError(TypedDict):
    code: int
    message: str


class RpcReply(TypedDict, total=False):
    result: object
    error: RpcError


class FrameTimeValue(TypedDict):
    current: float | None


class Diagnostics(TypedDict):
    frame_time_ms: FrameTimeValue
    frame_count: float | None


class OrbitAnglesValue(TypedDict):
    yaw: float
    pitch: float


class OrbitValue(TypedDict):
    current: OrbitAnglesValue
    target: OrbitAnglesValue


class PanValue(TypedDict):
    current: list[float]
    target: list[float]


class ZoomValue(TypedDict):
    current: float
    target: float


class OrbitCamValue(TypedDict):
    orbit: OrbitValue
    pan: PanValue
    zoom: ZoomValue
    update_request: str


class TargetInfoValue(TypedDict):
    physical_size: list[int]
    scale_factor: float


class CameraComputedValue(TypedDict):
    clip_from_view: list[float]
    target_info: TargetInfoValue | None


class CameraValue(TypedDict):
    viewport: object
    computed: CameraComputedValue


class QueryRow(TypedDict):
    entity: int
    components: dict[str, object]
    has: NotRequired[dict[str, bool]]


class ComponentsReply(TypedDict):
    components: dict[str, object]
    errors: dict[str, object]


class HomeSettingsValue(TypedDict):
    animation_duration_milliseconds: int


class CameraSettingsValue(TypedDict):
    home: HomeSettingsValue


class CameraSettingsReply(TypedDict):
    value: CameraSettingsValue


class AabbValue(TypedDict):
    center: list[float]
    half_extents: list[float]


class ToolValue(TypedDict):
    id: int
    definition: str


class WindowResolutionValue(TypedDict):
    physical_width: int
    physical_height: int
    scale_factor_override: float | None
    scale_factor: float


class WindowValue(TypedDict):
    resolution: WindowResolutionValue
    window_level: str


@dataclass(frozen=True)
class WindowLevelPending:
    """The session has not yet prepared the macOS window for capture."""


@dataclass(frozen=True)
class WindowLeftAlone:
    """The session found no unique primary window to raise."""


@dataclass(frozen=True)
class WindowRaised:
    """A window this session must restore when it closes."""

    entity: int
    restore_level: str


class RectValue(TypedDict):
    x: int
    y: int
    width: int
    height: int


class ShotReply(TypedDict, total=False):
    path: str
    status: str
    capture_kind: str
    bounds_kind: str
    rect: RectValue


class VerifiedValue(TypedDict):
    sha: str
    date: str


class ViewValue(TypedDict, total=False):
    target: str
    mode: str
    face: str
    yaw: float
    pitch: float
    margin: float
    focus: list[float]
    radius: float
    crop: str
    padding: int
    window: str
    setup: str
    settle: int
    note: str
    verified: VerifiedValue


class TimingRecord(TypedDict):
    time: str
    host: str
    sha: str
    port: int
    label: str
    view: str | None
    target: str | None
    mode: str
    face: NotRequired[str]
    crop: str
    window: str
    frame_ms: float | None
    resolve_ms: float
    move_ms: float
    settle_ms: float
    settle_frames: int
    capture_ms: float
    crop_ms: float
    total_ms: float
    width: int
    height: int
    bytes: int


class LegacySuccess(TimingRecord):
    """A successful shot line written before invocation records existed."""


class FailureReason(StrEnum):
    TIMEOUT = "timeout"
    ALREADY_IN_PROGRESS = "already_in_progress"
    BLACK_CAPTURE = "black_capture"
    EMPTY_CROP = "empty_crop"
    NO_APP = "no_app"
    INVALID_REQUEST = "invalid_request"
    NO_TARGET = "no_target"
    INVALID_PNG = "invalid_png"
    COPY_FAILED = "copy_failed"
    BRP_ERROR = "brp_error"
    SHOT_FAILED = "shot_failed"


class PresentSession(TypedDict):
    state: Literal["present"]
    value: str


class AbsentSession(TypedDict):
    state: Literal["absent"]


class SuccessfulAttempt(TimingRecord):
    status: Literal["success"]
    image_paths: list[str]


class FailedAttempt(TypedDict):
    status: Literal["failure"]
    label: str
    view: str | None
    image_paths: list[str]
    failure_reason: FailureReason
    error: str
    face: NotRequired[str]


class SuccessfulInvocation(TimingRecord):
    status: Literal["success"]
    invocation_kind: Literal["shot", "views_check"]
    exit_code: Literal[0]
    session: PresentSession | AbsentSession
    attempts: list[SuccessfulAttempt | FailedAttempt]


class FailedInvocation(TypedDict):
    time: str
    host: str
    port: int
    status: Literal["failure"]
    invocation_kind: Literal["shot", "views_check"]
    exit_code: int
    failure_reason: FailureReason
    error: str
    view: NotRequired[str | None]
    target: NotRequired[str | None]
    mode: NotRequired[str]
    face: NotRequired[str]
    session: PresentSession | AbsentSession
    attempts: list[SuccessfulAttempt | FailedAttempt]


class CaptureFailure(NamedTuple):
    reason: FailureReason
    error: str


@dataclass(frozen=True)
class UnparsedShotRequest:
    """No shot has been parsed from this invocation's request yet."""


@dataclass
class InProgressCaptureInvocation:
    kind: Literal["shot", "views_check"] = "shot"
    attempts: list[SuccessfulAttempt | FailedAttempt] = field(default_factory=list)
    successful_timings: list[TimingRecord] = field(default_factory=list)
    failures: list[CaptureFailure] = field(default_factory=list)
    shot: Shot | UnparsedShotRequest = field(default_factory=UnparsedShotRequest)
    orientation: DefaultAngles | ExplicitAngles | TargetFace | ResolvedTargetFace = field(default_factory=lambda: DefaultAngles())


class LaunchState(TypedDict):
    pid: int
    port: int
    scratch: str
    log: str
    binary: str
    started: str
    uncommitted_paths: NotRequired[list[str]]


@dataclass(frozen=True)
class AbsentLaunchRecord:
    """No launch metadata exists at the requested path."""


@dataclass(frozen=True)
class IncompleteLaunchRecord:
    reason: str


@dataclass(frozen=True)
class UnreadableLaunchRecord:
    reason: str


@dataclass(frozen=True)
class WholeLaunchRecord:
    state: LaunchState


LaunchRecord = AbsentLaunchRecord | IncompleteLaunchRecord | UnreadableLaunchRecord | WholeLaunchRecord


Vec3 = tuple[float, float, float]


class Pose(NamedTuple):
    """Where the orbit camera looks from: focus, angles in radians, and distance."""

    focus: Vec3
    yaw: float
    pitch: float
    radius: float


class CameraState(NamedTuple):
    """One read of the editor camera: its orbit pose and what projection needs."""

    pose: Pose
    update_request: str
    transform: list[float]
    clip_from_view: list[float]
    size: tuple[int, int]
    viewport_set: bool
    orbit_cam: OrbitCamValue
    scale_factor: float


class Sample(NamedTuple):
    state: CameraState
    frame: int


class Settled(NamedTuple):
    state: CameraState
    moved: bool
    frames: int


class Target(NamedTuple):
    entity: int
    label: str
    has_aabb: bool


class Rect(NamedTuple):
    x: int
    y: int
    width: int
    height: int


class RemoteFile(NamedTuple):
    """A shot Hana writes on another machine, before the copy back."""

    host: str
    path: str


class Bounds(NamedTuple):
    """The visible hierarchy and its mesh picking rules."""

    parents: dict[int, int]
    boxes: dict[int, tuple[list[float], AabbValue]]
    pass_through: frozenset[int] = frozenset()
    backfaces: frozenset[int] = frozenset()


class ProjectedBounds(NamedTuple):
    left: float
    top: float
    right: float
    bottom: float
    behind_camera: bool
    has_boxes: bool


class RayHit(NamedTuple):
    entity: int
    distance: float


@dataclass(frozen=True)
class RayMiss:
    """The ray hits no visible box."""


class LogicalPoint(TypedDict):
    x: float
    y: float


class LogicalRect(LogicalPoint):
    width: float
    height: float


class LogicalWindow(TypedDict):
    width: float
    height: float


class LocateReply(TypedDict):
    selector: str
    entity: int
    rect: LogicalRect
    click: LogicalPoint
    scale_factor: float
    window: LogicalWindow
    clipped: bool
    occluded: bool


@dataclass(frozen=True)
class DefaultAngles:
    """No angles supplied: use world yaw and pitch zero."""


class ExplicitAngles(NamedTuple):
    yaw: float
    pitch: float


class TargetFace(NamedTuple):
    """A target-local axis awaiting this run's world transform."""

    axis: str


class ResolvedTargetFace(NamedTuple):
    axis: str
    yaw: float
    pitch: float


@dataclass(frozen=True)
class NoHover:
    """Capture without moving the pointer."""


NO_HOVER = NoHover()


class HoverTarget(NamedTuple):
    selector: str


class TooltipOwner(NamedTuple):
    entity: int
    controllers: tuple[int, ...]


class ShownHoverHelp(NamedTuple):
    target: int
    controllers: tuple[int, ...]


@dataclass(frozen=True)
class Shot:
    """One normalized shot request, from a stored view or from the command line."""

    label: str
    view: str | None
    target: str | None
    mode: str
    orientation: DefaultAngles | ExplicitAngles | TargetFace | ResolvedTargetFace = DefaultAngles()
    margin: float = field(kw_only=True)
    focus: Vec3 | None = None
    radius: float | None = None
    crop: str = "none"
    padding: int = 0
    window: str | None = None
    setup: str | None = None
    settle: int = 0
    hover: NoHover | HoverTarget = NO_HOVER

    @property
    def yaw(self) -> float:
        if isinstance(self.orientation, TargetFace):
            raise RuntimeError("target face must be resolved before reading yaw")
        return 0.0 if isinstance(self.orientation, DefaultAngles) else self.orientation.yaw

    @property
    def pitch(self) -> float:
        if isinstance(self.orientation, TargetFace):
            raise RuntimeError("target face must be resolved before reading pitch")
        return 0.0 if isinstance(self.orientation, DefaultAngles) else self.orientation.pitch


@dataclass
class Result:
    """What one shot produced, for the caller and the timing log."""

    shot: Shot
    path: Path
    width: int
    height: int
    size_bytes: int
    crop_kind: str
    phases: dict[str, float]
    settle_frames: int


@cache
def worker_pool() -> ThreadPoolExecutor:
    """Create the worker pool when capture work first needs it."""
    return ThreadPoolExecutor(max_workers=conf.read("hana_shot").whole("workers"))


@dataclass(frozen=True)
class ConfiguredCallTimeout:
    """Use the configured BRP call timeout."""


CONFIGURED_CALL_TIMEOUT = ConfiguredCallTimeout()


@dataclass(frozen=True)
class HoverDeadline:
    selector: str
    limit: float
    expires: float

    def expired(self) -> HoverDeadlineExpired:
        return HoverDeadlineExpired(f"help for {self.selector} did not become ready to capture within {self.limit:g} s")

    def remaining(self) -> float:
        seconds = self.expires - time.monotonic()
        if seconds <= 0:
            raise self.expired()
        return seconds


# ---------------------------------------------------------------------------
# BRP


@dataclass
class TargetEvidence:
    """Names and geometry already read this run, for hints without another BRP call."""

    names: dict[int, str] = field(default_factory=dict)
    parents: dict[int, int] = field(default_factory=dict)
    aabb_entities: set[int] = field(default_factory=set)
    selector_candidates: list[str] = field(default_factory=list)

    def observe(self, rows: list[QueryRow]) -> None:
        for row in rows:
            entity, components = row["entity"], row["components"]
            name = components.get(NAME)
            if isinstance(name, str):
                self.names[entity] = name
            parent = components.get(CHILD_OF)
            if isinstance(parent, int):
                self.parents[entity] = parent
            if AABB in components or row.get("has", {}).get(AABB, False):
                self.aabb_entities.add(entity)
            elif row.get("has", {}).get(AABB) is False:
                self.aabb_entities.discard(entity)

    def parent_fit_hint(self, entity: int) -> str:
        visited = {entity}
        while entity in self.parents:
            entity = self.parents[entity]
            if entity in visited:
                break
            visited.add(entity)
            if entity in self.aabb_entities:
                name = f" ({self.names[entity]})" if entity in self.names else ""
                return f"; nearest ancestor with an AABB: --target entity:{entity}{name}"
        return ""


class Brp:
    """JSON-RPC over HTTP to one Hana instance; each call uses its own connection."""

    def __init__(self, port: int, *, settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
                 hover_deadline: HoverDeadline | NoHover = NO_HOVER) -> None:
        self.settings: conf.ConfigRead = conf.read("hana_shot") if isinstance(settings, UseConfiguredValue) else settings
        self.port: int = port
        self.host: str = self.settings.text("host")
        self.call_timeout: float = self.settings.number("call_timeout_seconds")
        self.target_evidence: TargetEvidence = TargetEvidence()
        self.hover_deadline: HoverDeadline | NoHover = hover_deadline

    def call(self, method: str, params: object = None,
             timeout: float | ConfiguredCallTimeout = CONFIGURED_CALL_TIMEOUT) -> object:
        if isinstance(timeout, ConfiguredCallTimeout):
            timeout = self.call_timeout
        hover_deadline = self.hover_deadline
        deadline_limits_call = False
        if isinstance(hover_deadline, HoverDeadline):
            remaining = hover_deadline.remaining()
            deadline_limits_call = remaining <= timeout
            timeout = min(timeout, remaining)
        body: dict[str, object] = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            body["params"] = params
        connection = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            connection.request("POST", "/", json.dumps(body), {"content-type": "application/json"})
            raw = connection.getresponse().read()
        except TimeoutError as exc:
            if deadline_limits_call and isinstance(hover_deadline, HoverDeadline):
                raise hover_deadline.expired() from exc
            if method == "brp_extras/screenshot":
                raise CaptureTimeout(
                    f"screenshot gave no answer in {timeout:.0f} s; stopped without resending "
                    + "(a late capture can crash Hana)"
                ) from exc
            raise Failure(f"{method} gave no answer in {timeout:.0f} s on port {self.port}") from exc
        except OSError as exc:
            raise Failure(f"no Hana answers on port {self.port}: {exc}") from exc
        finally:
            connection.close()
        reply = cast(RpcReply, json.loads(raw))
        error = reply.get("error")
        if error is not None:
            raise BrpCallError(method, error["code"], error["message"])
        if isinstance(hover_deadline, HoverDeadline):
            _ = hover_deadline.remaining()
        return reply.get("result")

    def query(self, params: dict[str, object]) -> list[QueryRow]:
        rows = cast(list[QueryRow], self.call("world.query", params))
        self.target_evidence.observe(rows)
        return rows

    def components(self, entity: int, paths: list[str]) -> dict[str, object]:
        reply = cast(ComponentsReply, self.call("world.get_components", {"entity": entity, "components": paths}))
        return reply["components"]

    def diagnostics(self) -> Diagnostics:
        return cast(Diagnostics, self.call("brp_extras/get_diagnostics"))

    def trigger(self, event: str, value: dict[str, object]) -> None:
        _ = self.call("world.trigger_event", {"event": event, "value": value})

    def invoke(self, command: str) -> None:
        _ = self.call("hana/invoke_command", {"command": command})

    def mutate(self, entity: int, component: str, path: str, value: object) -> None:
        _ = self.call(
            "world.mutate_components",
            {"entity": entity, "component": component, "path": path, "value": value},
        )


def frame_number(diagnostics: Diagnostics) -> int:
    count = diagnostics["frame_count"]
    if count is None:
        raise Failure("Hana reports no frame count yet; wait for startup to finish")
    return int(count)


def check_port(port: int, *, hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> None:
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    refused_port = hana_shot_settings.whole("refused_port")
    if port == refused_port:
        raise Refused(f"port {refused_port} is the user's own Hana; launch a test instance on another port")
    if not 1024 <= port <= 65535:
        raise Refused(f"--port must be 1024 to 65535, got {port}")


def elapsed_ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 1)


# ---------------------------------------------------------------------------
# Camera reads and moves


def camera_state(components: dict[str, object]) -> CameraState:
    orbit_cam = cast(OrbitCamValue, components[ORBIT_CAM])
    camera = cast(CameraValue, components[CAMERA])
    transform = cast(list[float], components[GLOBAL_TRANSFORM])
    target_info = camera["computed"]["target_info"]
    if target_info is None:
        raise Failure("the camera has no render target yet; wait for startup to finish")
    focus = orbit_cam["pan"]["current"]
    angles = orbit_cam["orbit"]["current"]
    pose = Pose(
        (focus[0], focus[1], focus[2]),
        angles["yaw"],
        angles["pitch"],
        orbit_cam["zoom"]["current"],
    )
    width, height = target_info["physical_size"]
    return CameraState(
        pose,
        orbit_cam["update_request"],
        transform,
        camera["computed"]["clip_from_view"],
        (width, height),
        camera["viewport"] is not None,
        orbit_cam,
        target_info["scale_factor"],
    )


class MacConsole(StrEnum):
    UNLOCKED = "unlocked"
    LOCKED = "locked"
    LOGIN_REQUIRED = "login required"
    UNAVAILABLE = "unavailable"


class MacConsoleReadFailure(Failure):
    """The ioreg output has no valid lock state."""

    def __init__(self, cause: str) -> None:
        super().__init__(f"cannot read the Mac lock state: {cause}")


MAC_LOCK_TEXT = "hana_shot.mac_locked"
# The Mac locked row on the Alerts page (scripts/alerts/registry.py).
MAC_LOCK_ALERT = 5
SSH_PROBE = ("ssh", "-T", "-o", "BatchMode=yes", "--")


def mac_console_state(output: bytes) -> MacConsole:
    """Read the Mac console login and lock state."""
    try:
        root = cast(object, plistlib.loads(output))
    except (ValueError, ExpatError, OverflowError, AttributeError, LookupError) as exc:
        raise MacConsoleReadFailure("invalid ioreg property list") from exc
    if not isinstance(root, dict):
        raise MacConsoleReadFailure("the ioreg property list must have a top-level dictionary")
    properties = cast(dict[str, object], root)
    locked = properties.get("IOConsoleLocked")
    if "IOConsoleLocked" in properties and not isinstance(locked, bool):
        raise MacConsoleReadFailure("IOConsoleLocked must be a boolean")
    users = properties.get("IOConsoleUsers")
    if not isinstance(users, list):
        raise MacConsoleReadFailure("IOConsoleUsers must be an array")
    console_users = 0
    for user in cast(list[object], users):
        if not isinstance(user, dict):
            raise MacConsoleReadFailure("IOConsoleUsers must contain dictionaries")
        session = cast(dict[str, object], user)
        on_console = session.get("kCGSSessionOnConsoleKey", False)
        login_done = session.get("kCGSessionLoginDoneKey", False)
        if not isinstance(on_console, bool):
            raise MacConsoleReadFailure("kCGSSessionOnConsoleKey must be a boolean")
        if not isinstance(login_done, bool):
            raise MacConsoleReadFailure("kCGSessionLoginDoneKey must be a boolean")
        if on_console and login_done:
            console_users += 1
    if console_users == 0:
        return MacConsole.LOGIN_REQUIRED
    if console_users > 1:
        raise MacConsoleReadFailure(f"expected one logged-in console user in IOConsoleUsers, found {console_users}")
    if "IOConsoleLocked" not in properties:
        raise MacConsoleReadFailure("IOConsoleLocked is missing")
    return MacConsole.LOCKED if locked else MacConsole.UNLOCKED


def probe_mac_console(remote: str | None, timeout: float) -> MacConsole:
    """Run ioreg on the Mac without an interactive SSH prompt."""
    command = ["/usr/sbin/ioreg", "-a", "-n", "Root", "-d1"]
    if remote is not None:
        command = [*SSH_PROBE, remote, *command]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return MacConsole.UNAVAILABLE
    if result.returncode != 0:
        return MacConsole.UNAVAILABLE
    return mac_console_state(result.stdout)


def mac_lock_cleared(pid: int, start: str, remote: str | None) -> bool:
    """Check whether the capture process ended, the Mac console is ready, or the Mac switch is off."""
    from scripts.mac_test import mac_test

    if mac_test.machine_switched_off("mac"):
        return True
    identity = process_start.process_start(pid)
    if isinstance(identity, (process_start.Gone, process_start.Zombie)):
        return True
    if isinstance(identity, process_start.Started) and identity.start != start:
        return True
    timeout = conf.read("hana_shot").number("call_timeout_seconds")
    return probe_mac_console(remote, timeout) is MacConsole.UNLOCKED


def resolve_owner(owner: str) -> str:
    """Use the given owner or the caller's owner in staff."""
    if owner := owner.strip():
        return owner
    from scripts.production import staff

    try:
        current = staff.runtime_id()
        if current and (row := staff.local_snapshot().owner_of(current)) is not None:
            return row.name
    except staff.StaffUnreadable:
        pass
    return ""


class Session:
    """One script run against one Hana: the camera, caches, and run-wide settings."""

    def __init__(self, brp: Brp, remote: str | None = None, *, owner: str = "") -> None:
        self.brp: Brp = brp
        self.settings: conf.ConfigRead = brp.settings
        self.remote: str | None = remote
        self.owner: str = owner
        self.remote_shots: int = 0
        # For a remote host, start_capture() checks the system.
        self.macos: bool = remote is None and sys.platform == "darwin"
        self.mac_lock_alert_sent: bool = False
        self.mac_lock_alert_key: str | None = None
        self.keep_awake: subprocess.Popen[bytes] | None = None
        self.camera: int = 0
        self.frame_ms: float | None = None
        self.rect_support: bool | None = None
        self.last_move: tuple[object, ...] | None = None
        self.last_state: CameraState | None = None
        self.window_level: WindowLevelPending | WindowLeftAlone | WindowRaised = WindowLevelPending()

    @cached_property
    def registered_components(self) -> list[str]:
        return cast(list[str], self.brp.call("world.list_components"))

    def start_capture(self) -> CameraState:
        """Check the Mac before the first camera read for a capture."""
        if self.remote is not None:
            self.macos = self.wait_for_remote_system(self.remote) == "Darwin"
        self.wait_for_mac()
        return self.start()

    def start(self) -> CameraState:
        camera_rows = worker_pool().submit(
            self.brp.query,
            {"data": {"components": [ORBIT_CAM, GLOBAL_TRANSFORM, CAMERA]}, "filter": {"with": [EDITOR_CAMERA]}},
        )
        diagnostics = worker_pool().submit(self.brp.diagnostics)
        rows = camera_rows.result()
        if len(rows) != 1:
            raise Failure(f"expected one editor camera, found {len(rows)}")
        self.camera = rows[0]["entity"]
        self.frame_ms = diagnostics.result()["frame_time_ms"]["current"]
        return camera_state(rows[0]["components"])

    def wait_for_remote_system(self, host: str) -> str:
        """Wait until SSH identifies the remote system."""
        reported = False
        while True:
            try:
                return remote_system(host, hana_shot_settings=self.settings)
            except Failure as error:
                if not reported:
                    print(f"hana_shot: waiting for {host}: {error}", file=sys.stderr)
                    reported = True
            time.sleep(self.settings.number("resend_seconds"))

    def wait_for_mac(self) -> None:
        """Wait for an unlocked Mac console with a logged-in user."""
        if not self.macos:
            return
        timeout = self.settings.number("call_timeout_seconds")
        state = probe_mac_console(self.remote, timeout)
        if state is not MacConsole.UNLOCKED:
            print(f"hana_shot: waiting for {self.remote or 'the Mac'} ({state})", file=sys.stderr)
        while state is not MacConsole.UNLOCKED:
            if state in (MacConsole.LOCKED, MacConsole.LOGIN_REQUIRED) and not self.mac_lock_alert_sent:
                self.send_mac_lock_alert()
            time.sleep(self.settings.number("resend_seconds"))
            state = probe_mac_console(self.remote, timeout)
        self.retire_mac_lock_alert()

    def send_mac_lock_alert(self) -> None:
        """Send the first confirmed lock or login alert for this run, or mark it sent without a key if disabled.

        The Alerts switch and the machine switch enabled.mac=off both disable it.
        """
        from scripts.mac_test import mac_test
        from scripts.notify import review

        if not switch.allowed(MAC_LOCK_ALERT) or mac_test.machine_switched_off("mac"):
            self.mac_lock_alert_sent = True
            return
        pid = os.getpid()
        identity = process_start.process_start(pid)
        if not isinstance(identity, process_start.Started):
            print("hana_shot: cannot read the process start time. The alert will retry.", file=sys.stderr)
            return
        self.mac_lock_alert_sent = True
        key = f"{MAC_LOCK_TEXT}:{pid}:{secrets.token_hex(8)}"
        self.mac_lock_alert_key = key
        probe = [sys.executable, str(Path(__file__).resolve()), "--mac-lock-cleared", str(pid), identity.start]
        if self.remote is not None:
            probe.append(self.remote)
        rendered = push_texts.render(MAC_LOCK_TEXT, owner=resolve_owner(self.owner))
        timeout = review.user_send_seconds() + self.settings.number("call_timeout_seconds")
        _ = push_texts.send_user_push(rendered, sender=rendered.sender, key=key, clears_when=shlex.join(probe),
                                      send_timeout_s=timeout)

    def retire_mac_lock_alert(self) -> None:
        """Retire the alert when the Mac console is ready or the run ends."""
        if self.mac_lock_alert_key is None:
            return
        sender = push_texts.render(MAC_LOCK_TEXT).sender
        command = push_texts.user_retire_argv(sender, self.mac_lock_alert_key)
        try:
            timeout = conf.read("send").number("user_cancel_timeout") + self.settings.number("call_timeout_seconds")
            result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
                                    timeout=timeout)
            if result.returncode == 0:
                self.mac_lock_alert_key = None
                return
            detail = failure_detail(result)
        except (conf.Unusable, OSError, subprocess.SubprocessError) as error:
            detail = str(error)
        print(f"hana_shot: could not retire the Mac lock alert: {detail}", file=sys.stderr)

    def close(self) -> None:
        """Retire the alert and restore the window."""
        try:
            self.restore_window_and_end_keep_awake()
        finally:
            self.retire_mac_lock_alert()

    def restore_window_and_end_keep_awake(self) -> None:
        """Undo window preparation without changing the active outcome."""
        window_level = self.window_level
        if isinstance(window_level, WindowRaised):
            try:
                self.brp.mutate(window_level.entity, WINDOW, ".window_level", window_level.restore_level)
            except Failure as exc:
                print(
                    f"hana_shot: could not put the window level back to {window_level.restore_level}: {exc}",
                    file=sys.stderr,
                )
        self.window_level = WindowLevelPending()
        if self.keep_awake is None:
            return
        keep_awake_process = self.keep_awake
        try:
            if self.remote is None:
                keep_awake_process.terminate()
            _ = keep_awake_process.communicate(timeout=self.settings.number("call_timeout_seconds"))
        except subprocess.TimeoutExpired:
            keep_awake_process.kill()
            _ = keep_awake_process.wait()
        self.keep_awake = None

    def read_camera(self) -> CameraState:
        return camera_state(self.brp.components(self.camera, [ORBIT_CAM, GLOBAL_TRANSFORM, CAMERA]))

    def sample(self) -> Sample:
        diagnostics = worker_pool().submit(self.brp.diagnostics)
        state = self.read_camera()
        return Sample(state, frame_number(diagnostics.result()))

    def frame_seconds(self) -> float:
        return max(self.settings.number("minimum_frame_seconds"),
                   (self.frame_ms or self.settings.number("default_frame_ms")) / 1000)

    def settle(self, before: CameraState, extra_frames: int) -> Settled:
        """Wait until the camera has moved and held still for a frame, or never moved.

        A BRP call can land in the frame that answered the previous call, so frames are
        counted from the frame counter, never from the number of calls.
        """
        limit = self.settings.number("settle_seconds")
        deadline = time.monotonic() + limit
        unchanged_frames = self.settings.whole("unchanged_frames")
        first: int | None = None
        moved_at: int | None = None
        previous: Sample | None = None
        while True:
            current = self.sample()
            if first is None:
                first = current.frame
            if moved_at is None and not same_view(current.state, before):
                moved_at = current.frame
            held = (
                previous is not None
                and current.frame > previous.frame
                and same_view(current.state, previous.state)
                and current.state.update_request == "None"
            )
            if moved_at is not None and held and current.frame >= moved_at + 1 + extra_frames:
                return Settled(current.state, True, current.frame - first)
            if moved_at is None and current.frame >= first + unchanged_frames + extra_frames:
                return Settled(current.state, False, current.frame - first)
            if time.monotonic() > deadline:
                raise Failure(
                    f"the camera did not settle within {limit:.0f} s"
                    + next_step(
                        "rerun the same command once; if it fails again, read the pose with `hana_shot.py pose` "
                        + "and shoot with `--mode pose --focus x,y,z --radius N` using that focus and radius "
                        + "(no fit move)"
                    )
                )
            previous = current

    def wait_frames(self, frames: int) -> None:
        if frames <= 0:
            return
        start = frame_number(self.brp.diagnostics())
        while frame_number(self.brp.diagnostics()) < start + frames:
            pass

    def fit(self, target: int, shot: Shot, margin: float) -> None:
        self.brp.trigger(ANIMATE_TO_FIT, {
            "camera": self.camera,
            "target": target,
            "yaw": shot.yaw,
            "pitch": shot.pitch,
            "margin": margin,
            "anchor": "Center",
            "offset_px": [0.0, 0.0],
            "viewport_insets": {"left": 0.0, "top": 0.0, "right": 0.0, "bottom": 0.0},
            "duration": {"secs": 0, "nanos": 0},
            "easing": "CubicOut",
        })

    def set_pose(self, before: CameraState, pose: Pose) -> None:
        value = cast(OrbitCamValue, json.loads(json.dumps(before.orbit_cam)))
        focus = [pose.focus[0], pose.focus[1], pose.focus[2]]
        angles: OrbitAnglesValue = {"yaw": pose.yaw, "pitch": pose.pitch}
        value["pan"]["current"] = focus
        value["pan"]["target"] = list(focus)
        value["orbit"]["current"] = angles
        value["orbit"]["target"] = {"yaw": pose.yaw, "pitch": pose.pitch}
        value["zoom"]["current"] = pose.radius
        value["zoom"]["target"] = pose.radius
        value["update_request"] = "ForceUpdate"
        self.brp.mutate(self.camera, ORBIT_CAM, "", value)


def same_view(first: CameraState, second: CameraState) -> bool:
    return first.transform == second.transform and first.pose == second.pose and first.size == second.size


def move(session: Session, shot: Shot, target: Target | None, before: CameraState, *,
         selected_fit: bool) -> Settled:
    """Send the shot's camera move and wait for it to settle."""
    hana_shot_settings = session.settings
    extra = shot.settle
    if shot.mode == "fit":
        assert target is not None
        if selected_fit:
            angles = {"yaw": shot.yaw, "pitch": shot.pitch}
            orbit = before.orbit_cam["orbit"]
            oriented = Settled(before, False, 0)
            if angles != orbit["current"] or angles != orbit["target"]:
                session.set_pose(before, Pose(before.pose.focus, shot.yaw, shot.pitch, before.pose.radius))
                oriented = session.settle(before, 0)
            session.brp.invoke(FOCUS_TARGET_COMMAND)
            settled = session.settle(oriented.state, extra)
            return Settled(settled.state, oriented.moved or settled.moved, oriented.frames + settled.frames)
        session.fit(target.entity, shot, shot.margin)
        settled = session.settle(before, extra)
        if settled.moved:
            return settled
        # An unchanged camera means the fit was rejected, or the camera already held this
        # fit. A fit with another margin tells the two apart.
        margin_probe = hana_shot_settings.number("margin_probe")
        probe = shot.margin + margin_probe if shot.margin + margin_probe <= hana_shot_settings.number("max_margin") else shot.margin - margin_probe
        session.fit(target.entity, shot, probe)
        probed = session.settle(settled.state, 0)
        if not probed.moved:
            raise Failure(
                f"fit on {target.label} was rejected: the camera did not move "
                + "(no visible geometry under the target, or an animation owns the camera)"
                + f"; retry without --view: shot --target {shlex.quote(target.label)} --mode pose "
                + "--focus 0,0,0 --radius 6 (set the focus and radius for your scene), "
                + "or fit a parent target that has geometry"
                + session.brp.target_evidence.parent_fit_hint(target.entity)
            )
        session.fit(target.entity, shot, shot.margin)
        settled = session.settle(probed.state, extra)
        if not settled.moved:
            raise Failure(f"fit on {target.label} did not return to margin {shot.margin}")
        return settled
    if shot.mode == "pose":
        assert shot.focus is not None and shot.radius is not None
        session.set_pose(before, Pose(shot.focus, shot.yaw, shot.pitch, shot.radius))
        return session.settle(before, extra)
    if shot.mode == "hana-frame":
        assert target is not None
        session.brp.trigger(ZOOM_TO_TARGET, {"entity": target.entity})
        return session.settle(before, extra)
    # Home animates over two seconds; a zero duration lands on the same pose in one frame.
    duration = home_duration(session)
    if duration:
        set_home_duration(session, 0)
    try:
        session.brp.invoke(RESET_HOME_COMMAND)
        return session.settle(before, extra)
    finally:
        if duration:
            set_home_duration(session, duration)


def home_duration(session: Session) -> int | None:
    try:
        reply = cast(CameraSettingsReply, session.brp.call("world.get_resources", {"resource": CAMERA_SETTINGS}))
    except BrpCallError:
        return None
    return reply["value"]["home"]["animation_duration_milliseconds"]


def set_home_duration(session: Session, milliseconds: int) -> None:
    _ = session.brp.call(
        "world.mutate_resources", {"resource": CAMERA_SETTINGS, "path": HOME_DURATION, "value": milliseconds},
    )


# ---------------------------------------------------------------------------
# Targets


class Selector(NamedTuple):
    kind: str
    value: str
    ordinal: int | None


def parse_selector(text: str) -> Selector:
    parts = SELECTOR_SCOPE.split(text, maxsplit=1)
    if len(parts) == 2:
        _ = parse_selector(parts[0])
        return parse_selector(parts[1])
    match = SELECTOR.fullmatch(text)
    if match is None:
        raise Refused(f"selector {text!r} must be name:<Name>, marker:<type path>, tool:<Kind>[#n or #-n] or entity:<id>")
    kind, value = match.group(1), match.group(2)
    ordinal: int | None = None
    if kind == "tool":
        indexed = TOOL_INDEX.fullmatch(value)
        if indexed is not None:
            value, ordinal = indexed.group(1), int(indexed.group(2))
    if kind == "entity" and not value.isdigit():
        raise Refused(f"entity:<id> takes a number, got {value!r}")
    return Selector(kind, value, ordinal)


def tool_kind(type_path: str) -> str:
    inner = type_path[len(TOOL_PREFIX):-1]
    return inner.rsplit("::", 1)[-1]


class ToolRow(NamedTuple):
    entity: int
    kind: str
    tool_id: int
    definition: str
    has_aabb: bool


def tool_rows(session: Session) -> list[ToolRow]:
    tool_types = [path for path in session.registered_components if path.startswith(TOOL_PREFIX)]
    rows = session.brp.query({
        "data": {"option": [*tool_types, NAME, CHILD_OF], "has": [AABB]},
        "filter": {"with": [SWITCH_SLIDER]},
    })
    tools: list[ToolRow] = []
    for row in rows:
        for path, value in row["components"].items():
            if path.startswith(TOOL_PREFIX):
                tool = cast(ToolValue, value)
                tools.append(ToolRow(row["entity"], tool_kind(path), tool["id"], tool["definition"], row.get("has", {}).get(AABB, False)))
                _ = session.brp.target_evidence.names.setdefault(row["entity"], f"{tool_kind(path)} ({tool['definition']})")
    tools.sort(key=lambda tool: tool.tool_id)
    return tools


def resolve(session: Session, text: str) -> list[Target]:
    """Every entity the selector names right now; ids change on every launch."""
    parts = SELECTOR_SCOPE.split(text, maxsplit=1)
    if len(parts) == 2:
        outer, inner = parts
        roots = resolve(session, outer)
        if not roots:
            return []
        try:
            root = require_one(session, outer, roots)
        except Failure as exc:
            raise Failure(f"{text}: outer {exc}") from exc
        parents = read_parents(session.brp)
        scope = descendants(parents, root.entity)
        if DRAWN_BY_SHOW in session.registered_components:
            for row in session.brp.query({"data": {"components": [DRAWN_BY_SHOW]}}):
                if row["components"][DRAWN_BY_SHOW] == root.entity:
                    scope.update(descendants(parents, row["entity"]))
        return [Target(target.entity, text, target.has_aabb) for target in resolve(session, inner) if target.entity in scope]
    selector = parse_selector(text)
    evidence = session.brp.target_evidence
    evidence.selector_candidates = []
    if selector.kind == "entity":
        entity = int(selector.value)
        try:
            present = cast(list[str], session.brp.call("world.list_components", {"entity": entity}))
        except BrpCallError:
            return []
        return [Target(entity, text, AABB in present)]
    if selector.kind == "name":
        rows = session.brp.query({"data": {"components": [NAME], "option": [CHILD_OF], "has": [AABB]}})
        evidence.selector_candidates = [cast(str, row["components"][NAME]) for row in rows]
        return [
            Target(row["entity"], text, row.get("has", {}).get(AABB, False))
            for row in rows
            if row["components"].get(NAME) == selector.value
        ]
    if selector.kind == "marker":
        try:
            rows = session.brp.query({
                "data": {"option": [NAME, CHILD_OF], "has": [AABB]},
                "filter": {"with": [selector.value]},
            })
        except BrpCallError as exc:
            raise Failure(f"marker {selector.value} is not a registered component: {exc.message}") from exc
        return [Target(row["entity"], text, row.get("has", {}).get(AABB, False)) for row in rows]
    wanted = selector.value.lower()
    tools = tool_rows(session)
    evidence.selector_candidates = sorted({tool.kind for tool in tools})
    matches = [
        tool for tool in tools
        if tool.kind.lower() == wanted or tool.definition.lower() == wanted
    ]
    if selector.ordinal is not None:
        if abs(selector.ordinal) > len(matches):
            return []
        matches = [matches[selector.ordinal - 1 if selector.ordinal > 0 else selector.ordinal]]
    return [Target(tool.entity, text, tool.has_aabb) for tool in matches]


def closest_target_hint(evidence: TargetEvidence, text: str, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> str:
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    selector = parse_selector(text)
    if selector.kind in ("name", "tool"):
        candidates = {candidate.lower(): candidate for candidate in evidence.selector_candidates}
        closest = get_close_matches(selector.value.lower(), sorted(candidates), n=hana_shot_settings.whole("selector_suggestions"))
        if closest:
            return "; closest: " + ", ".join(f"{selector.kind}:{candidates[name]}" for name in closest)
    return ""


def resolve_one(session: Session, shot: Shot) -> Target | None:
    if shot.target is None:
        return None
    targets = resolve(session, shot.target)
    if not targets and shot.setup is not None:
        targets = run_setup(session, shot)
    return require_one(session, shot.target, targets)


def require_one(session: Session, text: str, targets: list[Target]) -> Target:
    if len(targets) != 1:
        evidence = session.brp.target_evidence
        found = ", ".join(
            f"entity:{target.entity} ({evidence.names.get(target.entity, 'unnamed')})" for target in targets
        ) or "nothing"
        hint = ""
        if not targets:
            selector = parse_selector(text)
            if selector.kind == "entity":
                hint = "; entity ids change when Hana restarts; select by name:, tool: or marker: instead"
            else:
                hint = closest_target_hint(evidence, text, hana_shot_settings=session.settings)
            parts = SELECTOR_SCOPE.split(text, maxsplit=1)
            if len(parts) == 2:
                roots = resolve(session, parts[0])
                if not roots:
                    hint += f"; {text}: outer {parts[0]} found nothing"
                elif DRAWN_BY_SHOW not in session.registered_components and any(
                    tool.entity == roots[0].entity and tool.kind == "Show" for tool in tool_rows(session)
                ):
                    hint += "; this Hana does not reflect DrawnByShow, so a Show scope reaches only its children"
        raise Failure(f"{text} must name exactly one entity; found {found}{hint}")
    return targets[0]


def run_setup(session: Session, shot: Shot) -> list[Target]:
    """Run the view's Hana command, then wait for its target and a still camera."""
    hana_shot_settings = session.settings
    assert shot.setup is not None and shot.target is not None
    session.brp.invoke(shot.setup)
    setup_seconds = hana_shot_settings.number("setup_seconds")
    deadline = time.monotonic() + setup_seconds
    targets: list[Target] = []
    while not targets:
        if time.monotonic() > deadline:
            raise Failure(
                f"setup {shot.setup} ran but {shot.target} did not appear within {setup_seconds:.0f} s"
                + closest_target_hint(session.brp.target_evidence, shot.target, hana_shot_settings=hana_shot_settings)
                + next_step("run `hana_shot.py targets` to list the selectors that resolve now")
            )
        session.wait_frames(1)
        targets = resolve(session, shot.target)
    before = session.read_camera()
    _ = session.settle(before, 0)
    return targets


# ---------------------------------------------------------------------------
# Hierarchy crop


def read_parents(brp: Brp) -> dict[int, int]:
    return {row["entity"]: cast(int, row["components"][CHILD_OF])
            for row in brp.query({"data": {"components": [CHILD_OF]}})}


def start_bounds(session: Session) -> tuple[Future[dict[int, int]], Future[list[QueryRow]]]:
    has = [OUTSIDE_FIT_BOUNDS]
    if RAY_CAST_BACKFACES in session.registered_components:
        has.append(RAY_CAST_BACKFACES)
    parents = worker_pool().submit(read_parents, session.brp)
    boxes = worker_pool().submit(session.brp.query, {
        "data": {
            "components": [AABB, GLOBAL_TRANSFORM],
            "option": [VIEW_VISIBILITY, INHERITED_VISIBILITY, PICKABLE],
            "has": has,
        },
    })
    return parents, boxes


def finish_bounds(futures: tuple[Future[dict[int, int]], Future[list[QueryRow]]], *,
                  include_outside_fit: tuple[int, ...] = ()) -> Bounds:
    parents = futures[0].result()
    outside_fit_members = {entity for root in include_outside_fit for entity in descendants(parents, root)}
    boxes: dict[int, tuple[list[float], AabbValue]] = {}
    pass_through: set[int] = set()
    backfaces: set[int] = set()
    for row in futures[1].result():
        components = row["components"]
        if row.get("has", {}).get(OUTSIDE_FIT_BOUNDS, False) and row["entity"] not in outside_fit_members:
            continue
        if not visible(components.get(VIEW_VISIBILITY), components.get(INHERITED_VISIBILITY)):
            continue
        boxes[row["entity"]] = (cast(list[float], components[GLOBAL_TRANSFORM]), cast(AabbValue, components[AABB]))
        if cast(dict[str, object], components.get(PICKABLE, {})).get("should_block_lower") is False:
            pass_through.add(row["entity"])
        if row.get("has", {}).get(RAY_CAST_BACKFACES, False):
            backfaces.add(row["entity"])
    return Bounds(parents, boxes, frozenset(pass_through), frozenset(backfaces))


def visible(view: object, inherited: object) -> bool:
    if inherited is False:
        return False
    if isinstance(view, bool):
        return view
    if isinstance(view, int):
        return view & 1 == 1
    return True


def descendants(parents: dict[int, int], root: int) -> set[int]:
    children: dict[int, list[int]] = {}
    for child, parent in parents.items():
        children.setdefault(parent, []).append(child)
    found = {root}
    stack = [root]
    while stack:
        for child in children.get(stack.pop(), []):
            if child not in found:
                found.add(child)
                stack.append(child)
    return found


def affine_point(matrix: list[float], point: Vec3) -> Vec3:
    """Apply a Bevy GlobalTransform, serialized as x, y, z axes then translation."""
    x, y, z = point
    return (
        matrix[0] * x + matrix[3] * y + matrix[6] * z + matrix[9],
        matrix[1] * x + matrix[4] * y + matrix[7] * z + matrix[10],
        matrix[2] * x + matrix[5] * y + matrix[8] * z + matrix[11],
    )


def face_angles(matrix: list[float], axis: str) -> tuple[float, float]:
    """Orbit yaw/pitch for the camera offset along a target-local axis."""
    if axis not in FACES:
        raise Refused(f"--face {axis!r} is invalid; choose one of {', '.join(FACES)}")
    if len(matrix) != 12 or not all(math.isfinite(value) for value in matrix):
        raise Refused("--face needs a finite GlobalTransform; choose another --target or drop --face and use --yaw/--pitch")
    offset = "xyz".index(axis[1]) * 3
    sign = -1.0 if axis[0] == "-" else 1.0
    direction = [sign * value for value in matrix[offset:offset + 3]]
    length = math.hypot(*direction)
    if length == 0.0:
        raise Refused(f"--face {axis} has a zero-length axis; choose another --face or use --yaw/--pitch")
    x, y, z = (value / length for value in direction)
    if abs(y) >= math.cos(math.radians(1.0)):
        pitch = "1.55" if y > 0 else "-1.55"
        raise Refused(
            f"--face {axis} is within 1 degree of vertical: yaw is undefined and Hana's orbit pitch clamp prevents reaching it; "
            + f"drop --face and use --mode pose --yaw 0 --pitch {pitch} with --focus x,y,z --radius R to come close"
        )
    return math.atan2(x, z), math.asin(max(-1.0, min(1.0, y)))


def resolve_face(session: Session, shot: Shot, target: Target | None) -> Shot:
    if not isinstance(shot.orientation, (TargetFace, ResolvedTargetFace)):
        return shot
    assert target is not None
    components = session.brp.components(target.entity, [GLOBAL_TRANSFORM])
    matrix = cast(list[float], components[GLOBAL_TRANSFORM])
    yaw, pitch = face_angles(matrix, shot.orientation.axis)
    focus = shot.focus
    if shot.mode == "pose" and focus is None:
        focus = affine_point(matrix, (0.0, 0.0, 0.0))
    return replace(shot, orientation=ResolvedTargetFace(shot.orientation.axis, yaw, pitch), focus=focus)


def inverse_affine_point(matrix: list[float], point: Vec3) -> Vec3:
    a, b, c = matrix[0], matrix[3], matrix[6]
    d, e, f = matrix[1], matrix[4], matrix[7]
    g, h, i = matrix[2], matrix[5], matrix[8]
    determinant = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
    if abs(determinant) < 1e-12:
        raise Failure("the camera transform cannot be inverted")
    x = point[0] - matrix[9]
    y = point[1] - matrix[10]
    z = point[2] - matrix[11]
    return (
        ((e * i - f * h) * x - (b * i - c * h) * y + (b * f - c * e) * z) / determinant,
        (-(d * i - f * g) * x + (a * i - c * g) * y - (a * f - c * d) * z) / determinant,
        ((d * h - e * g) * x - (a * h - b * g) * y + (a * e - b * d) * z) / determinant,
    )


def project(clip_from_view: list[float], view: Vec3, *, check_depth: bool = False) -> tuple[float, float] | None:
    """Normalized device x and y of a view-space point, or None behind the camera."""
    x, y, z = view
    m = clip_from_view
    clip_x = m[0] * x + m[4] * y + m[8] * z + m[12]
    clip_y = m[1] * x + m[5] * y + m[9] * z + m[13]
    clip_w = m[3] * x + m[7] * y + m[11] * z + m[15]
    if clip_w <= 1e-6:
        return None
    if check_depth and not 0 <= m[2] * x + m[6] * y + m[10] * z + m[14] <= clip_w:
        return None
    return clip_x / clip_w, clip_y / clip_w


def project_bounds(bounds: Bounds, root: int, state: CameraState, *, own_aabb: bool = False) -> ProjectedBounds:
    """Project front-facing corners of visible boxes under the target."""
    width, height = state.size
    left, top, right, bottom = math.inf, math.inf, -math.inf, -math.inf
    any_box = False
    behind = False
    for entity in (root,) if own_aabb else descendants(bounds.parents, root):
        entry = bounds.boxes.get(entity)
        if entry is None:
            continue
        any_box = True
        transform, aabb = entry
        center, half = aabb["center"], aabb["half_extents"]
        for sx in (-1.0, 1.0):
            for sy in (-1.0, 1.0):
                for sz in (-1.0, 1.0):
                    local = (center[0] + sx * half[0], center[1] + sy * half[1], center[2] + sz * half[2])
                    ndc = project(state.clip_from_view, inverse_affine_point(state.transform, affine_point(transform, local)),
                                  check_depth=own_aabb)
                    if ndc is None:
                        behind = True
                        continue
                    px = (ndc[0] + 1) * 0.5 * width
                    py = (1 - ndc[1]) * 0.5 * height
                    left, right = min(left, px), max(right, px)
                    top, bottom = min(top, py), max(bottom, py)
    return ProjectedBounds(left, top, right, bottom, behind, any_box)


def hierarchy_rect(bounds: Bounds, root: int, state: CameraState, padding: int, evidence: TargetEvidence, *,
                   tooltips: tuple[int, ...] = (), own_aabb: bool = False) -> Rect:
    """Measure the crop target and include the visible help."""
    if state.viewport_set:
        raise Failure("the camera has a viewport; the hierarchy crop covers full-window cameras only")
    width, height = state.size
    projected = project_bounds(bounds, root, state, own_aabb=own_aabb)
    if not projected.has_boxes:
        raise Failure(
            "the target has no visible mesh bounds to crop to"
            + evidence.parent_fit_hint(root)
            + next_step("rerun with --crop none to shoot without a crop")
        )
    left, top, right, bottom = projected[:4]
    help_bounds = [project_bounds(bounds, controller, state) for controller in tooltips]
    if projected.behind_camera or any(not help.has_boxes or help.behind_camera for help in help_bounds):
        # Screen help can render without world boxes.
        left, top, right, bottom = 0.0, 0.0, float(width), float(height)
    else:
        for help in help_bounds:
            left, top = min(left, help.left), min(top, help.top)
            right, bottom = max(right, help.right), max(bottom, help.bottom)
    x0 = max(0, math.floor(left) - padding)
    y0 = max(0, math.floor(top) - padding)
    x1 = min(width, math.ceil(right) + padding)
    y1 = min(height, math.ceil(bottom) + padding)
    minimum = 1 if own_aabb else 2
    if x1 - x0 < minimum or y1 - y0 < minimum:
        raise Failure("the crop is empty: the target is off screen")
    return Rect(x0, y0, x1 - x0, y1 - y0)


def inverse_projection(matrix: list[float]) -> list[list[float]]:
    """Invert the column-major projection into rows for unprojection."""
    rows = [[matrix[column * 4 + row] for column in range(4)]
            + [float(row == column) for column in range(4)] for row in range(4)]
    for column in range(4):
        pivot = max(range(column, 4), key=lambda row: abs(rows[row][column]))
        rows[column], rows[pivot] = rows[pivot], rows[column]
        divisor = rows[column][column]
        if divisor == 0:
            raise Failure("the camera projection cannot be inverted")
        rows[column] = [value / divisor for value in rows[column]]
        for row in range(4):
            if row != column:
                factor = rows[row][column]
                rows[row] = [value - factor * pivot_value for value, pivot_value in zip(rows[row], rows[column])]
    return [row[4:] for row in rows]


def window_ray(state: CameraState, inverse: list[list[float]], px: float, py: float) -> tuple[Vec3, Vec3]:
    points: list[Vec3] = []
    for depth in (1.0, 1e-3):
        ndc = (2 * px / state.size[0] - 1, 1 - 2 * py / state.size[1], depth, 1.0)
        view = [sum(value * coordinate for value, coordinate in zip(row, ndc)) for row in inverse]
        points.append(affine_point(state.transform, (view[0] / view[3], view[1] / view[3], view[2] / view[3])))
    if state.clip_from_view[15] == 0:
        points[0] = (state.transform[9], state.transform[10], state.transform[11])
    return points[0], points[1]


def box_hit_distance(origin: Vec3, through: Vec3, transform: list[float], aabb: AabbValue, backfaces: bool) -> float:
    """Return the ray's entry distance, or infinity when it misses the box."""
    local_origin = inverse_affine_point(transform, origin)
    local_through = inverse_affine_point(transform, through)
    entry, exit_at = 0.0, math.inf
    inside = True
    for axis in range(3):
        low = aabb["center"][axis] - aabb["half_extents"][axis]
        high = aabb["center"][axis] + aabb["half_extents"][axis]
        inside = inside and low <= local_origin[axis] <= high
        direction = local_through[axis] - local_origin[axis]
        if direction == 0:
            if not low <= local_origin[axis] <= high:
                return math.inf
            continue
        first, last = sorted(((low - local_origin[axis]) / direction, (high - local_origin[axis]) / direction))
        entry, exit_at = max(entry, first), min(exit_at, last)
        if entry > exit_at:
            return math.inf
    if inside and not backfaces:
        return math.inf
    local_hit = [local_origin[axis] + entry * (local_through[axis] - local_origin[axis]) for axis in range(3)]
    hit = affine_point(transform, (local_hit[0], local_hit[1], local_hit[2]))
    return math.dist(origin, hit)


def ray_owner(bounds: Bounds, state: CameraState, inverse: list[list[float]], members: set[int], px: float, py: float) -> RayHit | RayMiss:
    origin, through = window_ray(state, inverse, px, py)
    nearest: RayHit | RayMiss = RayMiss()
    for entity, (transform, aabb) in bounds.boxes.items():
        if entity in bounds.pass_through and entity not in members:
            continue
        try:
            distance = box_hit_distance(origin, through, transform, aabb, entity in bounds.backfaces)
        except Failure:
            continue
        if math.isfinite(distance) and (isinstance(nearest, RayMiss) or distance < nearest.distance):
            nearest = RayHit(entity, distance)
    return nearest


def locate_target(session: Session, target: Target, state: CameraState, bounds: Bounds) -> LocateReply:
    if state.viewport_set:
        raise Refused("the camera has a viewport; locate covers full-window cameras only")
    projected = project_bounds(bounds, target.entity, state)
    if not projected.has_boxes:
        raise Failure("the target has no visible mesh bounds" + session.brp.target_evidence.parent_fit_hint(target.entity))
    if projected.left == math.inf:
        raise Failure("behind the camera" if projected.behind_camera else "off screen")
    width, height = state.size
    left, top = max(0.0, projected.left), max(0.0, projected.top)
    right, bottom = min(float(width), projected.right), min(float(height), projected.bottom)
    if right <= left or bottom <= top:
        raise Failure("off screen")
    center = ((left + right) / 2, (top + bottom) / 2)
    inverse = inverse_projection(state.clip_from_view)
    members = descendants(bounds.parents, target.entity)
    owner = ray_owner(bounds, state, inverse, members, *center)
    candidates: list[tuple[float, float]] = []
    covered: dict[int, int] = {}
    if isinstance(owner, RayHit) and owner.entity in members:
        candidates.append(center)
    occluded = isinstance(owner, RayHit) and owner.entity not in members
    grid = session.settings.whole("locate_grid")
    for column in range(grid):
        for row in range(grid):
            point = (left + (column + 0.5) * (right - left) / grid, top + (row + 0.5) * (bottom - top) / grid)
            hit = ray_owner(bounds, state, inverse, members, *point)
            if isinstance(hit, RayHit):
                if hit.entity in members:
                    candidates.append(point)
                else:
                    covered[hit.entity] = covered.get(hit.entity, 0) + 1
    if not candidates:
        if not covered:
            raise Failure(f"no clear click point on {target.label}")
        entity = max(covered, key=lambda item: covered[item])
        evidence = session.brp.target_evidence
        if entity not in evidence.names:
            _ = session.brp.query({"data": {"components": [NAME]}})
        raise Failure(f"covered by {evidence.names.get(entity, f'entity:{entity}')}")
    click = min(candidates, key=lambda point: math.dist(point, center))
    scale = state.scale_factor
    return {
        "selector": target.label, "entity": target.entity,
        "rect": {"x": left / scale, "y": top / scale, "width": (right - left) / scale, "height": (bottom - top) / scale},
        "click": {"x": click[0] / scale, "y": click[1] / scale},
        "scale_factor": scale, "window": {"width": width / scale, "height": height / scale},
        "clipped": projected.behind_camera or (left, top, right, bottom) != projected[:4], "occluded": occluded,
    }


def tooltip_owner(session: Session, target: Target, parents: dict[int, int]) -> TooltipOwner:
    """The nearest entity on the target's chain with tooltip controllers, else the target with none yet."""
    entity = target.entity
    visited: set[int] = set()
    while entity not in visited:
        visited.add(entity)
        components = session.brp.components(entity, [TOOLTIPS])
        controllers = cast(list[int], components.get(TOOLTIPS, []))
        if controllers:
            return TooltipOwner(entity, tuple(controllers))
        if entity not in parents:
            break
        entity = parents[entity]
    return TooltipOwner(target.entity, ())


def wait_hover_frame(session: Session, deadline: HoverDeadline) -> None:
    frame = frame_number(session.brp.diagnostics())
    interval = session.frame_seconds()
    while True:
        time.sleep(min(interval, deadline.remaining()))
        if frame_number(session.brp.diagnostics()) > frame:
            return


def move_pointer_to_target(session: Session, location: LocateReply, owner: ProjectedBounds,
                           deadline: HoverDeadline) -> None:
    click, window = location["click"], location["window"]
    scale = location["scale_factor"]
    last_x, last_y = window["width"] - 1 / scale, window["height"] - 1 / scale
    x, y = click["x"], click["y"]
    # Start at the edge with the most space outside the owner.
    gap, start_x, start_y = max((
        (owner.left / scale, 0.0, y), (owner.top / scale, x, 0.0),
        (last_x - owner.right / scale, last_x, y), (last_y - owner.bottom / scale, x, last_y),
    ), key=lambda approach: approach[0])
    if gap <= 0 or owner.behind_camera:
        start_x, start_y = max(((0.0, y), (x, 0.0), (last_x, y), (x, last_y)),
                               key=lambda point: math.dist(point, (x, y)))
    for step in (0.0, 1 / 3, 2 / 3, 1.0):
        position = [start_x + step * (x - start_x), start_y + step * (y - start_y)]
        _ = session.brp.call("brp_extras/move_mouse", {"position": position})
        wait_hover_frame(session, deadline)


def hover_for_shot(session: Session, hover: HoverTarget, state: CameraState) -> ShownHoverHelp:
    limit = session.settings.number("settle_seconds")
    deadline = HoverDeadline(hover.selector, limit, time.monotonic() + limit)
    hover_session = Session(Brp(session.brp.port, settings=session.settings, hover_deadline=deadline))
    hover_session.frame_ms = session.frame_ms
    target = require_one(hover_session, hover.selector, resolve(hover_session, hover.selector))
    bounds_reads = start_bounds(hover_session)
    parents = bounds_reads[0].result()
    owner = tooltip_owner(hover_session, target, parents)
    bounds = finish_bounds(bounds_reads, include_outside_fit=(owner.entity,))
    location = locate_target(hover_session, target, state, bounds)
    # A deadline before the pointer arrives is not a missing help: Hana had no hover to spawn it.
    move_pointer_to_target(hover_session, location, project_bounds(bounds, owner.entity, state), deadline)
    try:
        while True:
            # Some help, such as a rear jack's, spawns only while its target is hovered.
            if not owner.controllers:
                owner = tooltip_owner(hover_session, target, parents)
            shown = tuple(
                controller for controller in owner.controllers
                if hover_session.brp.components(controller, [VISIBILITY]).get(VISIBILITY) in ("Inherited", "Visible")
            )
            wait_hover_frame(hover_session, deadline)
            if shown:
                return ShownHoverHelp(target.entity, shown)
    except HoverDeadlineExpired:
        if owner.controllers:
            raise
        raise Refused(f"{target.label} has no tooltip controller on the target or its ancestors within {limit:g} s") from None


# ---------------------------------------------------------------------------
# Capture


def capture(session: Session, params: dict[str, object]) -> ShotReply:
    """Take one screenshot, resending only when extras refuses because one is in flight."""
    hana_shot_settings = session.settings
    session.wait_for_mac()
    deadline = time.monotonic() + hana_shot_settings.number("resend_seconds")
    capture_timeout = hana_shot_settings.number("capture_timeout_seconds")
    while True:
        try:
            return cast(ShotReply, session.brp.call("brp_extras/screenshot", params, timeout=capture_timeout))
        except BrpCallError as exc:
            if "already in progress" not in exc.message or time.monotonic() > deadline:
                raise
            time.sleep(session.frame_seconds())
            session.wait_for_mac()


def png_size(path: Path) -> tuple[int, int]:
    with path.open("rb") as handle:
        header = handle.read(24)
    if len(header) < 24 or header[:8] != PNG_SIGNATURE:
        raise Failure(f"{path} is not a PNG")
    return int.from_bytes(header[16:20], "big"), int.from_bytes(header[20:24], "big")


def is_png(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(len(PNG_SIGNATURE)) == PNG_SIGNATURE
    except OSError:
        return False


def remote_file(session: Session) -> RemoteFile | None:
    """A unique name on the remote host, for the same reason staging_path gives one."""
    if session.remote is None:
        return None
    session.remote_shots += 1
    return RemoteFile(session.remote, f"/tmp/hana_shot_{os.getpid()}_{session.remote_shots}.png")


def fetch(remote: RemoteFile, staging: Path, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> None:
    """Copy a shot from the remote host to staging, then remove it there in the background.

    Tailscale SSH can report exit 0 after a failure, so the copy counts only when a PNG arrived.
    """
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    source = f"{remote.host}:{remote.path}"
    try:
        copied = subprocess.run(
            ["scp", "-q", source, str(staging)],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=hana_shot_settings.number("copy_timeout_seconds"),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Failure(f"could not copy {source}: {exc}") from exc
    if copied.returncode != 0 or not is_png(staging):
        detail = copied.stderr.strip() or f"scp exited {copied.returncode}"
        raise Failure(f"no PNG came back from {source} ({detail}); the shot is left there")
    _ = worker_pool().submit(remove_remote, remote, hana_shot_settings=hana_shot_settings)


def remove_remote(remote: RemoteFile, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> None:
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    _ = subprocess.run(
        ["ssh", remote.host, "rm", "-f", remote.path],
        stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=hana_shot_settings.number("copy_timeout_seconds"),
    )


def remote_system(host: str, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> str:
    """Read the supported kernel name from non-interactive SSH."""
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    try:
        answer = subprocess.run(
            [*SSH_PROBE, host, "uname", "-s"],
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
            check=False, timeout=hana_shot_settings.number("call_timeout_seconds"),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Failure(f"could not ask {host} for its system over ssh: {exc}") from exc
    system = answer.stdout.strip()
    if answer.returncode != 0 or system not in ("Darwin", "Linux"):
        detail = answer.stderr.strip() or f"ssh exited {answer.returncode}"
        raise Failure(f"ssh {host} uname -s gave no supported system ({detail})")
    return system


def keep_awake(host: str, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> subprocess.Popen[bytes]:
    """Hold the remote display awake until Session.close; returns once caffeinate runs."""
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    process = subprocess.Popen(
        ["ssh", host, f"caffeinate -u -t {hana_shot_settings.whole('remote_awake_seconds')} & echo awake; cat > /dev/null; kill $!"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    started = worker_pool().submit(cast(IO[bytes], process.stdout).readline)
    try:
        awake = started.result(timeout=hana_shot_settings.number("call_timeout_seconds")).strip() == b"awake"
    except TimeoutError:
        awake = False
    if not awake:
        process.kill()
        _ = process.wait()
        raise Failure(f"could not keep the display awake on {host}: caffeinate did not start over ssh")
    return process


def magick() -> str:
    found = shutil.which("magick")
    if found is None:
        raise Failure("this extras has no rect crop and ImageMagick (magick) is not on PATH")
    return found


def magick_crop(source: Path, rect: Rect, destination: Path) -> None:
    geometry = f"{rect.width}x{rect.height}+{rect.x}+{rect.y}"
    result = subprocess.run(
        [magick(), str(source), "-crop", geometry, "+repage", str(destination)],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        raise Failure(f"magick crop failed: {result.stderr.strip()}")


def brightest(path: Path) -> float:
    result = subprocess.run(
        [magick(), str(path), "-scale", "64x64", "-format", "%[fx:maxima]", "info:"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        raise Failure(f"magick could not read {path}: {result.stderr.strip()}")
    return float(result.stdout.strip())


def staging_path(final: Path) -> Path:
    """A unique sibling name: extras hangs on two back-to-back requests for one path."""
    return final.with_name(f".{final.stem}-{os.getpid()}-{time.monotonic_ns()}{final.suffix}")


def frame_view(session: Session, shot: Shot, phases: dict[str, float]) -> tuple[Shot, Target | None, Settled]:
    start = time.perf_counter()
    if shot.window is not None:
        ensure_window(session, shot.window)
    if session.macos:
        keep_visible(session)
    target_future = worker_pool().submit(resolve_one, session, shot)
    before = session.read_camera()
    target = target_future.result()
    shot = resolve_face(session, shot, target)
    phases["resolve_ms"] = elapsed_ms(start)

    selected_fit = shot.mode == "fit" and target is not None and {
        row["entity"]
        for row in session.brp.query({"data": {}, "filter": {"with": [SELECTED]}})
    } == {target.entity}
    move_key = (shot.mode, target.entity if target else None, shot.yaw, shot.pitch, shot.margin,
                shot.focus, shot.radius, selected_fit)
    start = time.perf_counter()
    if (not selected_fit and move_key == session.last_move and session.last_state is not None
            and same_view(before, session.last_state)):
        settled = Settled(before, False, 0)
        phases["move_ms"] = 0.0
        phases["settle_ms"] = 0.0
    else:
        settled = move(session, shot, target, before, selected_fit=selected_fit)
        phases["move_ms"] = 0.0
        phases["settle_ms"] = elapsed_ms(start)
    session.last_move = move_key
    session.last_state = settled.state

    return shot, target, settled


def take(session: Session, shot: Shot, final: Path) -> Result:
    hana_shot_settings = session.settings
    total_start = time.perf_counter()
    phases: dict[str, float] = {}

    shot, target, settled = frame_view(session, shot, phases)
    hover_help = hover_for_shot(session, shot.hover, settled.state) if isinstance(shot.hover, HoverTarget) else shot.hover
    staging = staging_path(final)
    remote = remote_file(session)
    params: dict[str, object] = {"path": str(staging) if remote is None else remote.path, "camera": session.camera}
    crop_kind = "none"
    rect: Rect | None = None
    if shot.crop == "entity" and target is not None:
        if target.has_aabb and isinstance(hover_help, NoHover):
            params["entity"] = target.entity
            params["padding"] = shot.padding
            crop_kind = "entity"
        else:
            # Read the mesh bounds after the camera and tooltip change.
            tooltips = hover_help.controllers if isinstance(hover_help, ShownHoverHelp) else ()
            outside_fit = (hover_help.target, *tooltips) if isinstance(hover_help, ShownHoverHelp) else ()
            if target.has_aabb:
                outside_fit = (*outside_fit, target.entity)
            rect = hierarchy_rect(
                finish_bounds(start_bounds(session), include_outside_fit=outside_fit),
                target.entity, settled.state, shot.padding,
                session.brp.target_evidence, tooltips=tooltips, own_aabb=target.has_aabb,
            )
            crop_kind = "rect"

    start = time.perf_counter()
    try:
        cropped = False
        if rect is not None and session.rect_support is not False:
            try:
                _ = capture(session, {**params, "rect": rect._asdict()})
                session.rect_support = True
                cropped = True
            except BrpCallError as exc:
                if "unknown field `rect`" not in exc.message:
                    raise
                session.rect_support = False
        if not cropped:
            _ = capture(session, params)
        if remote is not None:
            fetch(remote, staging, hana_shot_settings=hana_shot_settings)
        phases["capture_ms"] = elapsed_ms(start)
        if rect is not None and not cropped:
            start = time.perf_counter()
            crop_kind = "magick"
            magick_crop(staging, rect, final)
            staging.unlink()
            phases["crop_ms"] = elapsed_ms(start)
        else:
            phases["crop_ms"] = 0.0
            _ = staging.replace(final)
    finally:
        staging.unlink(missing_ok=True)

    width, height = png_size(final)
    phases["total_ms"] = elapsed_ms(total_start)
    return Result(shot, final, width, height, final.stat().st_size, crop_kind, phases, settled.frames)


def ensure_window(session: Session, size: str) -> None:
    """Resize the primary window to a logical size and wait until the camera sees it."""
    hana_shot_settings = session.settings
    match = WINDOW_SIZE.fullmatch(size)
    if match is None:
        raise Refused(f"window must look like 1440x900, got {size!r}")
    rows = session.brp.query({"data": {"components": [WINDOW]}, "filter": {"with": [PRIMARY_WINDOW]}})
    if len(rows) != 1:
        raise Failure(f"expected one primary window, found {len(rows)}")
    window = cast(WindowValue, rows[0].get("components", {})[WINDOW])
    resolution = window["resolution"]
    scale = resolution["scale_factor_override"]
    if scale is None:
        scale = resolution["scale_factor"]
    width = round(int(match.group(1)) * scale)
    height = round(int(match.group(2)) * scale)
    if session.read_camera().size == (width, height):
        return
    entity = rows[0]["entity"]
    first = worker_pool().submit(session.brp.mutate, entity, WINDOW, ".resolution.physical_width", width)
    session.brp.mutate(entity, WINDOW, ".resolution.physical_height", height)
    first.result()
    deadline = time.monotonic() + hana_shot_settings.number("settle_seconds")
    while session.read_camera().size != (width, height):
        if time.monotonic() > deadline:
            raise Failure(f"the window did not reach {width}x{height} physical pixels; the window manager may refuse resizes")
    session.wait_frames(hana_shot_settings.whole("window_frames"))


def keep_visible(session: Session) -> None:
    """macOS draws nothing for a hidden window: raise it above others and wake the display."""
    hana_shot_settings = session.settings
    if not isinstance(session.window_level, WindowLevelPending):
        return
    rows = session.brp.query({"data": {"components": [WINDOW]}, "filter": {"with": [PRIMARY_WINDOW]}})
    prepared_window: WindowLeftAlone | WindowRaised = WindowLeftAlone()
    if len(rows) == 1:
        raw_window = rows[0].get("components", {}).get(WINDOW)
        window = cast(WindowValue, cast(object, raw_window)) if isinstance(raw_window, dict) else None
        level = window.get("window_level") if window is not None else None
        restore_level = level if isinstance(level, str) and level != "AlwaysOnTop" else "Normal"
        entity = rows[0]["entity"]
        prepared_window = WindowRaised(entity, restore_level)
        session.window_level = prepared_window
    try:
        if isinstance(prepared_window, WindowRaised):
            session.brp.mutate(prepared_window.entity, WINDOW, ".window_level", "AlwaysOnTop")
        if session.remote is not None:
            session.keep_awake = keep_awake(session.remote, hana_shot_settings=hana_shot_settings)
        else:
            caffeinate = shutil.which("caffeinate")
            if caffeinate is not None:
                session.keep_awake = subprocess.Popen(
                    [caffeinate, "-u", "-t", str(hana_shot_settings.whole("local_awake_seconds"))], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
        session.wait_frames(hana_shot_settings.whole("window_frames"))
        session.window_level = prepared_window
    except BaseException:
        session.restore_window_and_end_keep_awake()
        raise


# ---------------------------------------------------------------------------
# Output paths, timing log, git


def cache_directory() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "hana-shot"


def prune_shots(directory: Path, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> None:
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    now = time.time()
    max_age = hana_shot_settings.whole("max_age_seconds")
    max_bytes = hana_shot_settings.whole("shot_directory_bytes")
    kept: list[tuple[float, int, Path]] = []
    for path in directory.glob("*.png"):
        try:
            details = path.stat()
        except OSError:
            continue
        if now - details.st_mtime > max_age:
            path.unlink(missing_ok=True)
        else:
            kept.append((details.st_mtime, details.st_size, path))
    kept.sort()
    total = sum(size for _, size, _ in kept)
    for _, size, path in kept:
        if total < max_bytes:
            break
        path.unlink(missing_ok=True)
        total -= size


class CaptureOutput(StrEnum):
    SHOT = "shots"
    RECORDING = "recordings"

    @property
    def extension(self) -> str:
        return ".png" if self is CaptureOutput.SHOT else ".mp4"


def output_paths(kind: CaptureOutput, out: str | None, labels: list[str], *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> list[Path]:
    extension = kind.extension
    if out is not None and out.endswith(extension) and not (kind is CaptureOutput.RECORDING and Path(out).expanduser().is_dir()):
        if len(labels) != 1:
            raise Refused(f"--out names one {extension} file. Give a directory for several {kind.value}.")
        path = Path(out).expanduser().resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        return [path]
    if out is None:
        directory = cache_directory() / kind.value
        directory.mkdir(parents=True, exist_ok=True)
        if kind is CaptureOutput.SHOT:
            prune_shots(directory, hana_shot_settings=hana_shot_settings)
        # Two recordings on different ports can start in the same second.
        stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f" if kind is CaptureOutput.RECORDING else "%Y%m%dT%H%M%S")
        names = [f"{label}-{stamp}" for label in labels]
    else:
        directory = Path(out).expanduser().resolve()
        directory.mkdir(parents=True, exist_ok=True)
        names = list(labels)
    paths: list[Path] = []
    seen: set[str] = set()
    for name in names:
        unique = name
        suffix = 2
        while unique in seen:
            unique = f"{name}-{suffix}"
            suffix += 1
        seen.add(unique)
        paths.append(directory / f"{unique}{extension}")
    return paths


def git_sha(directory: Path, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> str:
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "--short=9", "HEAD"],
            capture_output=True, text=True, check=False, timeout=hana_shot_settings.number("git_timeout_seconds"),
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    return result.stdout.strip() if result.returncode == 0 else "unknown"


def git_toplevel(*, hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> Path | None:
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False, timeout=hana_shot_settings.number("git_timeout_seconds"),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return Path(result.stdout.strip()) if result.returncode == 0 else None


def timing_record(
    result: Result, port: int, sha: str, frame_ms: float | None, window: tuple[int, int], remote: str | None,
) -> TimingRecord:
    phases = result.phases
    record: TimingRecord = {
        "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        # The machine Hana ran on: its frame time and capture are what the line measures.
        "host": socket.gethostname() if remote is None else remote.rsplit("@", 1)[-1],
        "sha": sha,
        "port": port,
        "label": result.shot.label,
        "view": result.shot.view,
        "target": result.shot.target,
        "mode": result.shot.mode,
        "crop": result.crop_kind,
        "window": f"{window[0]}x{window[1]}",
        "frame_ms": None if frame_ms is None else round(frame_ms, 1),
        "resolve_ms": phases["resolve_ms"],
        "move_ms": phases["move_ms"],
        "settle_ms": phases["settle_ms"],
        "settle_frames": result.settle_frames,
        "capture_ms": phases["capture_ms"],
        "crop_ms": phases["crop_ms"],
        "total_ms": phases["total_ms"],
        "width": result.width,
        "height": result.height,
        "bytes": result.size_bytes,
    }
    if isinstance(result.shot.orientation, (TargetFace, ResolvedTargetFace)):
        record["face"] = result.shot.orientation.axis
    return record


def append_timing(record: SuccessfulInvocation | FailedInvocation) -> None:
    path = cache_directory() / "timings.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        _ = handle.write(json.dumps(record) + "\n")


def session_evidence() -> PresentSession | AbsentSession:
    for name in ("CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"):
        value = os.environ.get(name)
        if value:
            return {"state": "present", "value": value}
    return {"state": "absent"}


def failure_reason(exc: Refused | Failure | CaptureTimeout) -> FailureReason:
    if isinstance(exc, CaptureTimeout) or "gave no answer" in str(exc):
        return FailureReason.TIMEOUT
    if isinstance(exc, Refused):
        return FailureReason.INVALID_REQUEST
    if isinstance(exc, BrpCallError):
        if "already in progress" in exc.message.lower():
            return FailureReason.ALREADY_IN_PROGRESS
        return FailureReason.BRP_ERROR
    message = str(exc)
    if "no Hana answers" in message or "Hana exited" in message:
        return FailureReason.NO_APP
    if "must name exactly one entity" in message:
        return FailureReason.NO_TARGET
    if "not a PNG" in message:
        return FailureReason.INVALID_PNG
    if "could not copy" in message or "no PNG came back" in message:
        return FailureReason.COPY_FAILED
    if "crop is empty" in message:
        return FailureReason.EMPTY_CROP
    return FailureReason.SHOT_FAILED


def failed_attempt(shot: Shot, path: Path, reason: FailureReason, started_ns: int, error: str) -> FailedAttempt:
    try:
        image_paths = [str(path)] if path.is_file() and path.stat().st_mtime_ns >= started_ns else []
    except OSError:
        image_paths = []
    attempt: FailedAttempt = {
        "status": "failure", "label": shot.label, "view": shot.view,
        "image_paths": image_paths, "failure_reason": reason, "error": error,
    }
    if isinstance(shot.orientation, (TargetFace, ResolvedTargetFace)):
        attempt["face"] = shot.orientation.axis
    return attempt


def append_invocation(invocation: InProgressCaptureInvocation, port: int, remote: str | None, exit_code: int) -> None:
    if exit_code == 0 and invocation.successful_timings:
        success: SuccessfulInvocation = {
            **invocation.successful_timings[-1], "status": "success", "exit_code": 0,
            "invocation_kind": invocation.kind,
            "session": session_evidence(), "attempts": invocation.attempts,
        }
        append_timing(success)
        return
    failure: FailedInvocation = {
        "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "host": socket.gethostname() if remote is None else remote.rsplit("@", 1)[-1],
        "port": port, "status": "failure", "exit_code": exit_code,
        "invocation_kind": invocation.kind,
        "failure_reason": invocation.failures[0].reason if invocation.failures else FailureReason.SHOT_FAILED,
        "error": "\n".join(failure.error for failure in invocation.failures) or f"shot failed with exit code {exit_code}",
        "session": session_evidence(), "attempts": invocation.attempts,
    }
    if isinstance(invocation.orientation, (TargetFace, ResolvedTargetFace)):
        failure["face"] = invocation.orientation.axis
    if isinstance(invocation.shot, Shot):
        failure["view"] = invocation.shot.view
        failure["target"] = invocation.shot.target
        failure["mode"] = invocation.shot.mode
    append_timing(failure)


def write_invocation(invocation: InProgressCaptureInvocation, port: int, remote: str | None, exit_code: int) -> None:
    try:
        append_invocation(invocation, port, remote, exit_code)
    except OSError as exc:
        print(f"hana_shot: could not write timing record: {exc}", file=sys.stderr)


def report(result: Result) -> None:
    phases = result.phases
    print(result.path)
    print(
        f"hana_shot: {result.shot.label} {result.width}x{result.height} {phases['total_ms']:.0f} ms "
        + f"(resolve {phases['resolve_ms']:.0f}, settle {phases['settle_ms']:.0f} over {result.settle_frames} frames, "
        + f"capture {phases['capture_ms']:.0f}, crop {phases['crop_ms']:.0f} {result.crop_kind})",
        file=sys.stderr,
    )


# ---------------------------------------------------------------------------
# Views registry


def default_views_file(*, hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT) -> Path:
    top = git_toplevel(hana_shot_settings=hana_shot_settings)
    if top is None:
        raise Refused("not inside a git worktree; run in a Hana worktree (shot and views also take --views-file)")
    return top / "crates" / "hana" / "brp_views.toml"


def views_path(given: str | None, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> Path:
    return Path(given).expanduser().resolve() if given else default_views_file(hana_shot_settings=hana_shot_settings)


@dataclass(frozen=True)
class RefusedView:
    raw: object
    reason: str


@dataclass
class ViewRegistry:
    entries: dict[str, ViewValue | RefusedView] = field(default_factory=dict)

    def named(self, name: str) -> ViewValue:
        if name not in self.entries:
            raise Refused(f"no view named {name}")
        view = self.entries[name]
        if isinstance(view, RefusedView):
            raise Refused(view.reason)
        return view

    def select(self, requested: list[str], path: Path, failures: list[CaptureFailure]) -> list[str]:
        if requested and requested != ["all"]:
            missing: list[str] = []
            for name in requested:
                if name in self.entries:
                    _ = self.named(name)
                else:
                    missing.append(name)
            if missing:
                raise Refused(f"no view named {', '.join(missing)} in {path}; known: {', '.join(self.entries)}")
            return requested
        names: list[str] = []
        for name, view in self.entries.items():
            if isinstance(view, RefusedView):
                label = name if VIEW_NAME.fullmatch(name) else repr(name)
                reason = view.reason.removeprefix(f"view {name}: ")
                message = f"FAIL {label}: {reason}"
                failures.append(CaptureFailure(FailureReason.INVALID_REQUEST, message))
            else:
                names.append(name)
        if not names and failures:
            reasons = "\n".join(failure.error for failure in failures)
            raise Refused(f"0 passed, {len(failures)} failed in {path}\n{reasons}")
        for failure in failures:
            print(failure.error, file=sys.stderr)
        return names


def load_views(path: Path, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> ViewRegistry:
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    if not path.exists():
        raise Refused(f"no views file at {path}; run in a Hana worktree (shot and views also take --views-file)")
    try:
        document: dict[str, object] = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise Refused(f"{path} is not valid TOML: {exc}") from exc
    unknown_tables = [key for key in document if key != "views"]
    if unknown_tables:
        raise Refused(f"{path} may hold only [views.*] tables; found {', '.join(unknown_tables)}")
    raw = document.get("views", {})
    if not isinstance(raw, dict):
        raise Refused(f"{path}: views must be a table")
    views = ViewRegistry()
    for name, value in cast(dict[str, object], raw).items():
        try:
            views.entries[name] = validate_view(name, value, hana_shot_settings=hana_shot_settings)
        except Refused as exc:
            reason = str(exc)
            if not reason.startswith("view "):
                reason = f"view {name}: {reason}"
            views.entries[name] = RefusedView(value, reason)
    return views


def view_name_refusal(name: str) -> Refused:
    example = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")[:64] or "view"
    return Refused(f"view name {name!r} must be lowercase letters, digits and hyphens; use {example!r}, for example")


def validate_view(name: str, value: object, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> ViewValue:
    if VIEW_NAME.fullmatch(name) is None:
        raise view_name_refusal(name)
    if not isinstance(value, dict):
        raise Refused(f"view {name} must be a table, got {value!r}")
    table = cast(dict[str, object], value)
    unknown = [key for key in table if key not in VIEW_KEYS]
    if unknown:
        raise Refused(f"view {name} has unknown keys: {', '.join(unknown)}")

    def expect(key: str, kind: type | tuple[type, ...]) -> None:
        if key in table and (not isinstance(table[key], kind) or isinstance(table[key], bool)):
            raise Refused(f"view {name}: {key} has the wrong type, got {table[key]!r}")

    for key in ("target", "mode", "face", "crop", "window", "setup", "note"):
        expect(key, str)
    for key in ("yaw", "pitch", "margin", "radius"):
        expect(key, (int, float))
    for key in ("padding", "settle"):
        expect(key, int)
    focus = table.get("focus")
    if focus is not None and not (
        isinstance(focus, list)
        and len(cast(list[object], focus)) == 3
        and all(isinstance(item, (int, float)) for item in cast(list[object], focus))
    ):
        raise Refused(f"view {name}: focus must be three numbers, got {focus!r}")
    verified = table.get("verified")
    if verified is not None and not (
        isinstance(verified, dict)
        and all(isinstance(cast(dict[str, object], verified).get(key), str) for key in ("sha", "date"))
    ):
        raise Refused(f"view {name}: verified must be {{ sha = \"...\", date = \"...\" }}, got {verified!r}")
    view = cast(ViewValue, cast(object, table))
    _ = shot_from_view(name, view, hana_shot_settings=hana_shot_settings)
    return view


def number(value: float | int | None, fallback: float) -> float:
    return fallback if value is None else float(value)


def request_orientation(face: str | None, yaw: float | None, pitch: float | None) -> DefaultAngles | ExplicitAngles | TargetFace:
    """Convert optional parser/TOML values into the requested orientation's meaning."""
    if face is not None:
        if face not in FACES:
            raise Refused(f"--face {face!r} is invalid; choose one of {', '.join(FACES)}")
        if yaw is not None or pitch is not None:
            raise Refused("--face conflicts with explicit --yaw or --pitch (view keys yaw/pitch); drop --face or drop both angle options")
        return TargetFace(face)
    if yaw is not None or pitch is not None:
        return ExplicitAngles(number(yaw, 0.0), number(pitch, 0.0))
    return DefaultAngles()


def shot_from_view(name: str, view: ViewValue, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> Shot:
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    focus_values = view.get("focus")
    shot = Shot(
        label=name,
        view=name,
        target=view.get("target"),
        mode=view.get("mode", "fit"),
        orientation=request_orientation(view.get("face"), view.get("yaw"), view.get("pitch")),
        margin=number(view.get("margin"), hana_shot_settings.number("default_margin")),
        focus=None if focus_values is None else (float(focus_values[0]), float(focus_values[1]), float(focus_values[2])),
        radius=view.get("radius"),
        crop=view.get("crop", "none"),
        padding=view.get("padding", 0),
        window=view.get("window"),
        setup=view.get("setup"),
        settle=view.get("settle", 0),
    )
    validate_shot(shot, hana_shot_settings=hana_shot_settings)
    return shot


def validate_shot(shot: Shot, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> None:
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    where = f"view {shot.view}" if shot.view else "shot"
    if shot.mode not in MODES:
        raise Refused(f"{where}: mode must be one of {', '.join(MODES)}, got {shot.mode!r}")
    if shot.crop not in CROPS:
        raise Refused(f"{where}: crop must be entity or none, got {shot.crop!r}")
    face = isinstance(shot.orientation, (TargetFace, ResolvedTargetFace))
    if face and shot.target is None:
        raise Refused(f"{where}: --face needs a target; add --target name:<Name> or --target tool:<Kind>")
    if face and shot.mode not in ("fit", "pose"):
        raise Refused(f"{where}: --face requires angles; use --mode fit or --mode pose instead of {shot.mode}")
    if shot.mode in ("fit", "hana-frame") and shot.target is None:
        raise Refused(f"{where}: {shot.mode} needs a target")
    if shot.mode == "pose" and ((shot.focus is None and not face) or shot.radius is None):
        missing = (["--focus"] if shot.focus is None and not face else []) + (["--radius"] if shot.radius is None else [])
        raise Refused(f"{where}: pose needs {' and '.join(missing)}; example: --mode pose --focus 0,0,0 --radius 6")
    if shot.crop == "entity" and shot.target is None:
        raise Refused(f"{where}: crop entity needs a target")
    max_margin = hana_shot_settings.number("max_margin")
    if not 0.0 <= shot.margin <= max_margin:
        raise Refused(
            f"{where}: --margin must be 0 to {max_margin}; got {shot.margin}; "
            + "fraction of the viewport kept clear on each side (0.1 = 10%)"
        )
    if shot.padding < 0 or shot.settle < 0:
        raise Refused(f"{where}: padding and settle cannot be negative, got padding={shot.padding}, settle={shot.settle}")
    if shot.target is not None:
        _ = parse_selector(shot.target)
    if shot.window is not None and WINDOW_SIZE.fullmatch(shot.window) is None:
        raise Refused(f"{where}: window must look like 1440x900, got {shot.window!r}")


def toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else toml_value(key)


def toml_value(value: object, *, refused: bool = False) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not refused and not math.isfinite(value):
            raise Refused("views hold finite numbers only")
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace(chr(127), r"\u007f")
    if isinstance(value, (date, local_time)):
        return value.isoformat()
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(item, refused=refused) for item in cast(list[object], value)) + "]"
    if isinstance(value, dict):
        items = cast(dict[str, object], value)
        return "{ " + ", ".join(f"{toml_key(key)} = {toml_value(item, refused=refused)}" for key, item in items.items()) + " }"
    raise Refused(f"cannot write {value!r} to TOML")


def format_view(name: str, view: ViewValue | RefusedView) -> str:
    table = cast(dict[str, object], view.raw if isinstance(view, RefusedView) else cast(object, view))
    lines = [f"[views.{toml_key(name)}]"]
    width = max((len(key) for key in table), default=0)
    # Match taplo for valid views. Keep the original key order for refused views.
    for key in table if isinstance(view, RefusedView) else sorted(table):
        lines.append(f"{toml_key(key).ljust(width)} = {toml_value(table[key], refused=isinstance(view, RefusedView))}")
    return "\n".join(lines) + "\n"


def write_views(path: Path, views: ViewRegistry) -> None:
    entries = views.entries
    for name, view in entries.items():
        if isinstance(view, RefusedView) and not isinstance(view.raw, dict):
            raise Refused(f"{view.reason}. Repair it with views add {name} --replace.")
    text = VIEWS_HEADER + "".join("\n" + format_view(name, view) for name, view in entries.items())
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    _ = temporary.write_text(text)
    _ = temporary.replace(path)


# ---------------------------------------------------------------------------
# Launch and shutdown


def launch_state_path(port: int) -> Path:
    return cache_directory() / "launches" / f"{port}.json"


def _write_launch_state(state_path: Path, state: LaunchState) -> None:
    temporary = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=state_path.parent,
        prefix=f".{state_path.name}.", suffix=".tmp", delete=False,
    )
    temporary_path = Path(temporary.name)
    try:
        with temporary:
            json.dump(state, temporary)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, state_path)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise


def _read_launch_state(state_path: Path) -> LaunchRecord:
    """Read the launch record for shutdown."""
    try:
        value = cast(object, json.loads(state_path.read_text()))
    except FileNotFoundError:
        return AbsentLaunchRecord()
    except ValueError as error:
        return IncompleteLaunchRecord(f"invalid JSON: {error}")
    except OSError as error:
        return UnreadableLaunchRecord(str(error))
    if not isinstance(value, dict):
        return IncompleteLaunchRecord("expected a JSON object")
    fields = cast(dict[str, object], value)
    missing = [key for key in ("pid", "binary", "log", "scratch") if key not in fields]
    if missing:
        return IncompleteLaunchRecord(f"missing {', '.join(missing)}")
    pid = fields["pid"]
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return IncompleteLaunchRecord("pid must be a positive integer")
    for key in ("binary", "log", "scratch"):
        if not isinstance(fields[key], str) or not fields[key]:
            return IncompleteLaunchRecord(f"{key} must be a nonempty string")
    return WholeLaunchRecord(cast(LaunchState, cast(object, fields)))


def port_answers(port: int, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> bool:
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    try:
        with socket.create_connection((hana_shot_settings.text("host"), port), timeout=hana_shot_settings.number("port_probe_seconds")):
            return True
    except OSError:
        return False


def panic_lines(log: Path, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> list[str]:
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    try:
        lines = log.read_text(errors="replace").splitlines()
    except OSError:
        return []
    found: list[str] = []
    for index, line in enumerate(lines):
        if "panic" in line.lower():
            found.extend(lines[index:index + hana_shot_settings.whole("panic_context_lines")])
    return found[:hana_shot_settings.whole("panic_max_lines")]


def uncommitted_build_paths(root: Path, executable: Path, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> list[str]:
    """Dirty build inputs that predate the binary, or every dirty input before a build."""
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", "crates/", "Cargo.toml", "Cargo.lock"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=hana_shot_settings.number("git_status_seconds"), check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    dirty: dict[str, bool] = {}
    records = iter(result.stdout.split(b"\0"))
    for record in records:
        if len(record) < 4:
            continue
        status = record[:2]
        path = os.fsdecode(record[3:])
        if path.startswith("crates/") or path in ("Cargo.toml", "Cargo.lock"):
            dirty[path] = b"D" in status
        if b"R" in status or b"C" in status:
            # In -z format the destination comes first, followed by the original path.
            original = os.fsdecode(next(records, b""))
            if b"R" in status and (original.startswith("crates/") or original in ("Cargo.toml", "Cargo.lock")):
                dirty[original] = True
    try:
        if not executable.is_file():
            return sorted(dirty)
        built_ns = executable.stat().st_mtime_ns
    except OSError:
        return []
    included: list[str] = []
    for path, deleted in dirty.items():
        if deleted:
            included.append(path)
            continue
        try:
            if (root / path).stat().st_mtime_ns <= built_ns:
                included.append(path)
        except OSError:
            continue
    return sorted(included)


def build_paths_label(paths: list[str], *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> str:
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    limit = hana_shot_settings.whole("dirty_path_limit")
    label = ", ".join(paths[:limit])
    return label + (f", and {len(paths) - limit} more" if len(paths) > limit else "")


@dataclass(frozen=True)
class SavedScene:
    """A saved Hana scene, the toolbox beside it, and the tool that strips the scene for a test copy."""

    scene: Path
    toolbox: Path
    strip_tool: Path

    @classmethod
    def at(cls, scene: Path) -> SavedScene:
        strip_tool = Path(__file__).resolve().parents[2] / STRIP_SCENE_TOOL
        saved = cls(scene, scene.with_name("toolbox.hana.ron"), strip_tool)
        for path in (saved.scene, saved.toolbox, saved.strip_tool):
            if not path.is_file():
                raise Refused(f"--scene needs {path}")
        return saved

    def copy_into(self, config: Path) -> None:
        """Write a stripped scene copy and the toolbox into the launch config; never write the saved files."""
        folder = config / "Hana"
        folder.mkdir()
        stripped = subprocess.run(
            [sys.executable, str(self.strip_tool), str(self.scene), str(folder / "scene.hana.ron")],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
        )
        if stripped.returncode != 0:
            raise Failure(f"{self.strip_tool} exited with {stripped.returncode}: {stripped.stderr.strip()}")
        _ = shutil.copyfile(self.toolbox, folder / "toolbox.hana.ron")


def check_saved_scene_kept(log: Path, port: int) -> None:
    """Fail when Hana replaced the saved scene instead of loading it, and keep a copy of the log."""
    lines = log.read_text(errors="replace").splitlines()
    for number, line in enumerate(lines, start=1):
        marker = next((marker for marker in SCENE_LOST_MARKERS if marker in line), None)
        if marker is None or WARMUP_LOG_TARGET in line:
            continue
        kept = scratch.new(word=f"hana-shot-{port}-scene-lost") / log.name
        _ = shutil.copyfile(log, kept)
        raise Failure(f"Hana did not keep the saved scene: line {number} shows '{marker}': {line.strip()} (log kept at {kept})")


def launch(port: int, worktree: str | None, binary: str | None, purpose: str = "", owner: str = "", *,
    scene: Path | None = None,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    capture_session: Session | Literal["no_capture"] = "no_capture",
) -> tuple[LaunchState, subprocess.Popen[bytes]]:
    """Start a Hana build on a test port with scratch config and wait until the scene shows."""
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    if not purpose.strip():
        raise Refused("a test Hana launch needs --purpose <feature under test>")
    if scene is not None and sys.platform == "darwin":
        raise Refused("--scene needs Linux: macOS ignores XDG_CONFIG_HOME, so Hana would not read the copy")
    check_port(port, hana_shot_settings=hana_shot_settings)
    if isinstance(capture_session, Session) and capture_session.macos:
        capture_session.wait_for_mac()

    saved = SavedScene.at(scene.expanduser().resolve()) if scene is not None else None
    if port_answers(port, hana_shot_settings=hana_shot_settings):
        raise Refused(f"something already listens on port {port}; shut it down or pick another port")
    root = Path(worktree).expanduser().resolve() if worktree else git_toplevel(hana_shot_settings=hana_shot_settings)
    if root is None or not (root / "crates" / "hana").is_dir():
        raise Refused("run inside a Hana worktree or pass --worktree")
    executable = Path(binary).expanduser().resolve() if binary else root / "target" / "debug" / "hana"
    uncommitted_paths = uncommitted_build_paths(root, executable, hana_shot_settings=hana_shot_settings)
    if not executable.is_file():
        hint = f"; uncommitted edits in crates/ or the root Cargo files will be included by a build: {build_paths_label(uncommitted_paths, hana_shot_settings=hana_shot_settings)}" if uncommitted_paths else ""
        raise Refused(f"no Hana binary at {executable}; build it first (cargo build -p hana){hint}")
    if uncommitted_paths:
        print(
            f"hana_shot: warning: {executable} was built after uncommitted edits in crates/ or the root Cargo files, "
            + f"so this Hana runs that code: {build_paths_label(uncommitted_paths, hana_shot_settings=hana_shot_settings)}",
            file=sys.stderr,
        )
    owner = resolve_owner(owner)
    with ExitStack() as cleanup:
        # Keep the folder after a successful launch. Hana still reads it.
        launch_folder = scratch.new(word=f"hana-shot-{port}")
        _ = cleanup.callback(shutil.rmtree, launch_folder, ignore_errors=True)
        config = launch_folder / "config"
        config.mkdir()
        if saved is not None:
            saved.copy_into(config)
        log = launch_folder / "hana.log"
        command = [
            "env", f"XDG_CONFIG_HOME={config}", *([f"HOME={launch_folder}"] if saved is not None else []),
            f"BRP_EXTRAS_PORT={port}",
            f"HANA_TEST_PURPOSE={purpose.strip()}", f"HANA_TEST_OWNER={owner}",
            f"BEVY_ASSET_ROOT={root / 'crates' / 'hana'}", str(executable),
        ]
        direnv = shutil.which("direnv")
        if direnv is not None and (root / ".envrc").exists():
            command = [direnv, "exec", str(root), *command]
        if sys.platform == "darwin":
            print("hana_shot: macOS ignores XDG_CONFIG_HOME; this Hana reads your real config", file=sys.stderr)
        process: subprocess.Popen[bytes] | None = None
        try:
            with log.open("wb") as handle:
                process = subprocess.Popen(
                    command, cwd=root, stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            state: LaunchState = {
                "pid": process.pid,
                "port": port,
                "scratch": str(launch_folder),
                "log": str(log),
                "binary": str(executable),
                "started": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            if uncommitted_paths:
                state["uncommitted_paths"] = uncommitted_paths
            state_path = launch_state_path(port)
            state_path.parent.mkdir(parents=True, exist_ok=True)
            _write_launch_state(state_path, state)
            start = time.monotonic()
            from scripts.buildlog import record
            _ = record.launch(state_path, root)
            wait_ready(Brp(port, settings=hana_shot_settings), process, log)
            if saved is not None:
                check_saved_scene_kept(log, port)
            print(f"hana_shot: Hana pid {process.pid} ready on port {port} in {time.monotonic() - start:.1f} s (log {log})", file=sys.stderr)
            _ = cleanup.pop_all()
            return state, process
        except BaseException:
            if process is not None:
                shutdown(port, process, owned_folder=launch_folder, hana_shot_settings=hana_shot_settings)
            raise


def wait_ready(brp: Brp, process: subprocess.Popen[bytes], log: Path) -> None:
    hana_shot_settings = brp.settings
    ready_seconds = hana_shot_settings.number("ready_seconds")
    poll_seconds = hana_shot_settings.number("poll_seconds")
    warm_frame_ms = hana_shot_settings.number("warm_frame_ms")
    deadline = time.monotonic() + ready_seconds
    while True:
        if process.poll() is not None:
            lines = panic_lines(log, hana_shot_settings=hana_shot_settings)
            detail = ("; " + " | ".join(lines)) if lines else ""
            raise Failure(f"Hana exited with {process.returncode} during startup{detail}")
        if READY_LOG_LINE in log.read_text(errors="replace"):
            break
        if time.monotonic() > deadline:
            raise Failure(f"Hana did not log '{READY_LOG_LINE}' within {ready_seconds:.0f} s")
        time.sleep(poll_seconds)
    warm_deadline = time.monotonic() + hana_shot_settings.number("warm_seconds")
    while time.monotonic() < warm_deadline:
        try:
            frame_ms = brp.diagnostics()["frame_time_ms"]["current"]
        except Failure:
            frame_ms = None
        if frame_ms is not None and frame_ms < warm_frame_ms:
            return
        time.sleep(poll_seconds)


def process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def same_binary(pid: int, binary: str) -> bool:
    """Whether one argument of pid is the recorded binary; a process that exits during the read does not count.

    A wrapper (direnv, env) counts: its arguments name the binary before it execs into it.
    """
    if sys.platform == "darwin":
        listing = subprocess.run(
            ["ps", "-ww", "-p", str(pid), "-o", "command="], capture_output=True, text=True, check=False,
        )
        return listing.returncode == 0 and f" {binary} " in f" {listing.stdout.strip()} "
    try:
        return binary.encode() in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except (FileNotFoundError, ProcessLookupError):
        return False


def report_retained_launch_folder(path: Path, reason: str) -> None:
    print(f"kept for a manual removal list: {path} (hana_shot, {reason})", file=sys.stderr)


def retained_launch_path(state_path: Path) -> Path:
    """Choose a record path outside the active launch lookup."""
    retained = state_path.parent / "retained"
    retained.mkdir(mode=0o700, exist_ok=True)
    return retained / f"{state_path.stem}-{secrets.token_hex(8)}.json"


def clean_temporary_launch_records(state_path: Path, launch_record: LaunchRecord) -> None:
    """Retire temporary records after shutdown."""
    reported: set[Path] = set()
    expired: list[Path] = []
    for path in sorted(state_path.parent.glob(f".{state_path.name}.*.tmp")):
        candidate = _read_launch_state(path)
        if isinstance(candidate, IncompleteLaunchRecord):
            expired.append(path)
        elif isinstance(candidate, WholeLaunchRecord):
            folder = Path(candidate.state["scratch"])
            if isinstance(launch_record, WholeLaunchRecord) and folder == Path(launch_record.state["scratch"]):
                expired.append(path)
            else:
                _ = path.rename(retained_launch_path(state_path))
                if folder not in reported:
                    report_retained_launch_folder(folder, "temporary launch record kept")
                    reported.add(folder)
        elif isinstance(candidate, UnreadableLaunchRecord):
            print(f"hana_shot: kept unreadable temporary launch record {path}: {candidate.reason}", file=sys.stderr)
    # Keep the active fallback until every other complete record is archived.
    for path in expired:
        path.unlink(missing_ok=True)


def shutdown(port: int, process: subprocess.Popen[bytes] | None = None, *,
    owned_folder: Path | Literal["saved_launch"] = "saved_launch",
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> None:
    """Stop Hana and show any panic lines. Keep folders from saved launch records."""
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    check_port(port, hana_shot_settings=hana_shot_settings)
    shutdown_seconds = hana_shot_settings.number("shutdown_seconds")
    poll_seconds = hana_shot_settings.number("poll_seconds")
    signal_grace_seconds = hana_shot_settings.number("signal_grace_seconds")
    state_path = launch_state_path(port)
    record = _read_launch_state(state_path)
    launch_record = record
    if not isinstance(launch_record, WholeLaunchRecord):
        temporary_records: list[tuple[int, Path]] = []
        for temporary_path in state_path.parent.glob(f".{state_path.name}.*.tmp"):
            try:
                temporary_records.append((temporary_path.stat().st_mtime_ns, temporary_path))
            except FileNotFoundError:
                continue
        for entry in sorted(temporary_records, key=lambda entry: entry[0], reverse=True):
            candidate = _read_launch_state(entry[1])
            if isinstance(candidate, WholeLaunchRecord):
                launch_record = candidate
                break
    shutdown_answered = False
    try:
        _ = Brp(port, settings=hana_shot_settings).call("brp_extras/shutdown", timeout=hana_shot_settings.number("shutdown_call_seconds"))
        shutdown_answered = True
    except Failure:
        pass
    if not isinstance(launch_record, WholeLaunchRecord) and process is not None:
        # A state-write failure can leave only the process owned by this launch.
        try:
            _ = process.wait(timeout=shutdown_seconds)
        except subprocess.TimeoutExpired:
            for signal_number in (signal.SIGTERM, signal.SIGKILL):
                try:
                    process_group.send_process_group(process.pid, signal_number)
                except ProcessLookupError:
                    break
                time.sleep(signal_grace_seconds)
            try:
                _ = process.wait(timeout=signal_grace_seconds)
            except subprocess.TimeoutExpired:
                pass
    if isinstance(launch_record, WholeLaunchRecord):
        state = launch_record.state
        pid = process.pid if process is not None else state["pid"]
        deadline = time.monotonic() + shutdown_seconds
        while time.monotonic() < deadline:
            if process is not None:
                if process.poll() is not None:
                    break
            elif not process_alive(pid):
                break
            time.sleep(poll_seconds)
        else:
            if process is not None or same_binary(pid, state["binary"]):
                for signal_number in (signal.SIGTERM, signal.SIGKILL):
                    try:
                        process_group.send_process_group(pid, signal_number)
                    except ProcessLookupError:
                        break
                    time.sleep(signal_grace_seconds)
        lines = panic_lines(Path(state["log"]), hana_shot_settings=hana_shot_settings)
        if lines:
            print(f"hana_shot: Hana on port {port} logged a panic:", file=sys.stderr)
            for line in lines:
                print(f"  {line}", file=sys.stderr)
        folder = Path(state["scratch"])
        if folder != owned_folder:
            _write_launch_state(retained_launch_path(state_path), state)
            report_retained_launch_folder(folder, "Hana shut down")
    else:
        deadline = time.monotonic() + shutdown_seconds
        while port_answers(port, hana_shot_settings=hana_shot_settings):
            if time.monotonic() >= deadline:
                raise Failure(
                    f"Hana on port {port} still answers after {shutdown_seconds:g} s without a whole launch record"
                    + next_step(f"run shutdown again on port {port} after the launch finishes starting"),
                )
            time.sleep(poll_seconds)
    clean_temporary_launch_records(state_path, launch_record)
    state_path.unlink(missing_ok=True)
    if isinstance(record, (IncompleteLaunchRecord, UnreadableLaunchRecord)):
        print(
            f"hana_shot: launch record {state_path} is unreadable ({record.reason}); "
            + f"asked Hana on port {port} to stop and removed the record; "
            + f"check scratch.py list for new folders, or scratch parent {tempfile.gettempdir()} for old hana-shot-{port}-* folders",
            file=sys.stderr,
        )
    if shutdown_answered or isinstance(launch_record, WholeLaunchRecord):
        print(f"hana_shot: Hana on port {port} shut down", file=sys.stderr)
    else:
        print(
            f"hana_shot: no Hana answered on port {port}; if a launch on this port is still starting, "
            + "run shutdown again when the next launch reports the port in use",
            file=sys.stderr,
        )


def warn_detached_launch() -> None:
    if process_stop.DETACHED_SLICE_ENV in os.environ:
        print("hana_shot: this Hana ends when the detached run ends. To keep Hana open, run launch from your session.",
              file=sys.stderr)


@contextmanager
def instance(port: int, launch_first: bool, shutdown_after: bool, worktree: str | None, binary: str | None, purpose: str = "", owner: str = "", *,
    scene: Path | None = None,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
    capture_session: Session | Literal["no_capture"] = "no_capture",
) -> Generator[Brp]:
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    check_port(port, hana_shot_settings=hana_shot_settings)
    if launch_first and not shutdown_after:
        warn_detached_launch()
    with ExitStack() as shutdown_actions, ExitStack() as capture_cleanup:
        if isinstance(capture_session, Session):
            _ = capture_cleanup.callback(capture_session.close)
        process: subprocess.Popen[bytes] | None = None
        owned_folder: Path | Literal["saved_launch"] = "saved_launch"
        if launch_first:
            state, process = launch(port, worktree, binary, purpose, owner, scene=scene,
                                    hana_shot_settings=hana_shot_settings, capture_session=capture_session)
            if shutdown_after:
                owned_folder = Path(state["scratch"])
                _ = shutdown_actions.callback(shutil.rmtree, owned_folder, ignore_errors=True)
        if shutdown_after:
            _ = shutdown_actions.callback(shutdown, port, process, owned_folder=owned_folder, hana_shot_settings=hana_shot_settings)
        yield capture_session.brp if isinstance(capture_session, Session) else Brp(port, settings=hana_shot_settings)


# ---------------------------------------------------------------------------
# Commands


class Arguments(argparse.Namespace):
    command: str = ""
    seconds: int = 0
    webp: bool = False
    action: str = ""
    port: int = 0
    view: list[str] | None = None
    target: str | None = None
    hover: str | None = None
    mode: str | None = None
    face: str | None = None
    yaw: float | None = None
    pitch: float | None = None
    margin: float | None = None
    focus: str | None = None
    radius: float | None = None
    crop: str | None = None
    padding: int | None = None
    window: str | None = None
    setup: str | None = None
    settle: int | None = None
    note: str | None = None
    name: str | None = None
    out: str | None = None
    views_file: str | None = None
    launch: bool = False
    shutdown: bool = False
    remote: str | None = None
    worktree: str | None = None
    binary: str | None = None
    scene: Path | None = None
    purpose: str = ""
    owner: str = ""
    from_current: bool = False
    replace: bool = False
    since: str | None = None
    json: bool = False


def parse_focus(text: str) -> Vec3:
    parts = text.split(",")
    try:
        values = [float(part) for part in parts]
    except ValueError as exc:
        raise Refused(f"--focus takes x,y,z, got {text!r}") from exc
    if len(values) != 3:
        raise Refused(f"--focus takes x,y,z, got {text!r}")
    return (values[0], values[1], values[2])


def shot_from_arguments(args: Arguments, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> Shot:
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    mode = args.mode or ("fit" if args.target else "home")
    target = args.target
    label = f"{mode}-{LABEL_UNSAFE.sub('_', target.rsplit(':', 1)[-1].rsplit('::', 1)[-1])}" if target else mode
    shot = Shot(
        label=label,
        view=None,
        target=target,
        mode=mode,
        orientation=request_orientation(args.face, args.yaw, args.pitch),
        margin=args.margin if args.margin is not None else hana_shot_settings.number("default_margin"),
        focus=parse_focus(args.focus) if args.focus else None,
        radius=args.radius,
        crop=args.crop or "none",
        padding=args.padding or 0,
        window=args.window,
        setup=args.setup,
        settle=args.settle or 0,
    )
    validate_shot(shot, hana_shot_settings=hana_shot_settings)
    return shot


def with_overrides(shot: Shot, args: Arguments, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> Shot:
    """Apply run-wide flags that also make sense on a stored view."""
    if args.face is not None:
        if isinstance(shot.orientation, ExplicitAngles):
            raise Refused("--face conflicts with explicit view yaw/pitch; drop --face or remove the view's yaw/pitch keys")
        shot = replace(shot, orientation=request_orientation(args.face, args.yaw, args.pitch))
    elif isinstance(shot.orientation, (TargetFace, ResolvedTargetFace)) and (args.yaw is not None or args.pitch is not None):
        _ = request_orientation(shot.orientation.axis, args.yaw, args.pitch)
    if isinstance(shot.orientation, (TargetFace, ResolvedTargetFace)) and shot.mode == "pose" and args.focus is not None:
        shot = replace(shot, focus=parse_focus(args.focus))
    if args.window is not None:
        shot = replace(shot, window=args.window)
    if args.settle is not None:
        shot = replace(shot, settle=args.settle)
    validate_shot(shot, hana_shot_settings=hana_shot_settings)
    return shot


@contextmanager
def recording_lock(port: int, mode: Literal["shared", "exclusive"]) -> Generator[None]:
    path = cache_directory() / f"recording-{port}.lock"
    with ExitStack() as cleanup:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            lock = cleanup.enter_context(file_lock.shared(path) if mode == "shared" else file_lock.exclusive(path, wait=False))
        except OSError as exc:
            if mode == "exclusive":
                raise Failure(f"Cannot lock {path}: {exc}") from exc
            # A recording needs this lock file, so no recording can run without it.
            lock = file_lock.LockResult.ACQUIRED
        if lock is file_lock.LockResult.BUSY:
            raise Refused(f"Another Hana command runs now on port {port}. Try again when it ends.")
        yield


@contextmanager
def capture_instance(args: Arguments, *, hana_shot_settings: conf.ConfigRead) -> Generator[Session]:
    """Use one session for the launch check and capture."""
    session = Session(Brp(args.port, settings=hana_shot_settings), args.remote, owner=args.owner)
    with (
        recording_lock(args.port, "shared"),
        instance(args.port, args.launch, args.shutdown, args.worktree, args.binary, args.purpose, args.owner,
                 scene=args.scene, hana_shot_settings=hana_shot_settings, capture_session=session),
    ):
        _ = session.start_capture()
        yield session


def run_shots(
    session: Session, shots: list[Shot], out: str | None, on_result: Callable[[Result], None],
    invocation: InProgressCaptureInvocation,
) -> list[Result]:
    hana_shot_settings = session.settings
    if shots:
        invocation.shot = shots[0]
    sha = git_sha(Path.cwd(), hana_shot_settings=hana_shot_settings)
    results: list[Result] = []
    paths = output_paths(CaptureOutput.SHOT, out, [shot.label for shot in shots], hana_shot_settings=hana_shot_settings)
    for shot, path in zip(shots, paths, strict=True):
        invocation.shot = shot
        invocation.orientation = shot.orientation
        started_ns = time.time_ns()
        try:
            result = take(session, shot, path)
        except (Refused, Failure, CaptureTimeout) as exc:
            reason = failure_reason(exc)
            invocation.attempts.append(failed_attempt(shot, path, reason, started_ns, str(exc)))
            invocation.failures.append(CaptureFailure(reason, str(exc)))
            raise
        window = session.last_state.size if session.last_state else (0, 0)
        timing = timing_record(result, session.brp.port, sha, session.frame_ms, window, session.remote)
        invocation.successful_timings.append(timing)
        invocation.attempts.append({
            **timing, "status": "success", "image_paths": [str(result.path)],
        })
        on_result(result)
        results.append(result)
    return results


def command_shot(args: Arguments, invocation: InProgressCaptureInvocation, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> int:
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    if args.view and args.target:
        raise Refused("give --view or --target, not both")
    refusals: list[CaptureFailure] = []
    if args.view:
        path = views_path(args.views_file, hana_shot_settings=hana_shot_settings)
        views = load_views(path, hana_shot_settings=hana_shot_settings)
        names = views.select(args.view, path, refusals)
        shots = [with_overrides(shot_from_view(name, views.named(name), hana_shot_settings=hana_shot_settings),
                                args, hana_shot_settings=hana_shot_settings) for name in names]
        if not shots:
            raise Refused(f"no views to shoot in {path}")
    else:
        shots = [shot_from_arguments(args, hana_shot_settings=hana_shot_settings)]
    if args.hover is not None:
        _ = parse_selector(args.hover)
        shots = [replace(shot, hover=HoverTarget(args.hover)) for shot in shots]
    invocation.orientation = shots[0].orientation
    invocation.shot = shots[0]
    with capture_instance(args, hana_shot_settings=hana_shot_settings) as session:
        _ = run_shots(session, shots, args.out, report, invocation)
    invocation.failures.extend(refusals)
    return 2 if refusals else 0


class RecordingStarted(TypedDict):
    width: int
    height: int


class SavedRecording(TypedDict):
    path: str
    duration: float
    frames: int
    repeated_frames: int
    bytes: int
    stop_reason: str


def record_window(brp: Brp, path: Path, seconds: int) -> tuple[RecordingStarted, SavedRecording]:
    stop = partial(brp.call, "brp_extras/stop_recording", timeout=brp.settings.number("recording_timeout_seconds"))
    # Defer signals during both calls so we collect exactly the result we own.
    with ExitStack() as cleanup:
        if current_thread() is main_thread():
            _ = cleanup.callback(signal.signal, signal.SIGINT, signal.getsignal(signal.SIGINT))
            _ = signal.signal(signal.SIGINT, lambda signum, frame: cancellation.stop(KeyboardInterrupt()))
        with cancellation.deferred_stops():
            try:
                started = cast(RecordingStarted, brp.call("brp_extras/start_recording", {
                    "path": str(path), "max_seconds": seconds,
                }))
            except BrpCallError as exc:
                if exc.code == -32601:
                    raise Failure("This Hana has no recording feature. Enable the recording feature of bevy_brp_extras.") from exc
                raise Failure(exc.message) from exc
            try:
                cancellation.interruptible(partial(time.sleep, seconds))
            except BaseException:
                try:
                    _ = stop()
                except Exception as exc:
                    print(f"hana_shot: {exc}", file=sys.stderr)
                raise
            saved = cast(SavedRecording, stop())
    return started, saved


def make_webp(source: Path, fps: int) -> None:
    final = source.with_suffix(".webp")
    staging = staging_path(final)
    try:
        result = subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(source),
             "-vf", f"fps={fps}", "-c:v", "libwebp_anim", "-loop", "0", str(staging)],
            stderr=subprocess.PIPE, text=True, errors="replace",
        )
        if result.returncode:
            raise Failure(f"ffmpeg failed: {result.stderr.strip()}")
        _ = staging.replace(final)
    except OSError as exc:
        raise Failure(f"Cannot save {final}: {exc}") from exc
    finally:
        staging.unlink(missing_ok=True)
    print(final)
    print(f"hana_shot: WebP {final.stat().st_size} bytes", file=sys.stderr)


def command_record(args: Arguments, *, settings: conf.ConfigRead) -> int:
    check_port(args.port, hana_shot_settings=settings)
    if args.seconds < 1:
        raise Refused("--seconds must be a whole number of at least 1")
    if args.webp and shutil.which("ffmpeg") is None:
        raise Refused("Install ffmpeg to use --webp.")
    shot = None
    if args.view:
        if len(args.view) != 1:
            raise Refused("give one stored view for a recording")
        name = args.view[0]
        views = load_views(default_views_file(hana_shot_settings=settings), hana_shot_settings=settings)
        shot = shot_from_view(name, views.named(name), hana_shot_settings=settings)
    with recording_lock(args.port, "exclusive"):
        session = Session(Brp(args.port, settings=settings))
        try:
            session.wait_for_mac()
            if shot is not None:
                _ = session.start()
                _ = frame_view(session, shot, {})
            elif session.macos:
                keep_visible(session)
            label = shot.label if shot else "recording"
            [path] = output_paths(CaptureOutput.RECORDING, args.out, [label], hana_shot_settings=settings)
            session.wait_for_mac()
            started, saved = record_window(session.brp, path.absolute(), args.seconds)
        finally:
            session.close()
    print(saved["path"])
    print(
        f"hana_shot: {started['width']}x{started['height']} {saved['duration']:.3f} s "
        + f"{saved['frames']} frames, {saved['repeated_frames']} repeated frames, {saved['bytes']} bytes",
        file=sys.stderr,
    )
    early = saved["stop_reason"] not in ("max_seconds", "requested")
    if early:
        print(f"hana_shot: recording stopped early: {saved['stop_reason']}", file=sys.stderr)
    if args.webp:
        make_webp(path, settings.whole("webp_frames_per_second"))
    return int(early)


def command_pose(args: Arguments, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> int:
    with (
        recording_lock(args.port, "shared") if args.action == "set" else nullcontext(),
        instance(args.port, False, False, None, None, hana_shot_settings=hana_shot_settings) as brp,
    ):
        session = Session(brp)
        state = session.start()
        if args.action == "set":
            if args.focus is None and args.yaw is None and args.pitch is None and args.radius is None:
                raise Refused("pose set needs --focus x,y,z, --yaw, --pitch or --radius; the rest keep their values")
            current = state.pose
            pose = Pose(
                parse_focus(args.focus) if args.focus else current.focus,
                current.yaw if args.yaw is None else args.yaw,
                current.pitch if args.pitch is None else args.pitch,
                current.radius if args.radius is None else args.radius,
            )
            session.set_pose(state, pose)
            state = session.settle(state, 0).state
        pose = state.pose
        print(json.dumps({
            "focus": [round(value, 6) for value in pose.focus],
            "yaw": round(pose.yaw, 6),
            "pitch": round(pose.pitch, 6),
            "radius": round(pose.radius, 6),
            "window": f"{state.size[0]}x{state.size[1]}",
        }))
    return 0


def command_locate(args: Arguments, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> int:
    assert args.target is not None
    _ = parse_selector(args.target)
    with instance(args.port, False, False, None, None, hana_shot_settings=hana_shot_settings) as brp:
        session = Session(brp)
        state = session.start()
        orbit = state.orbit_cam
        if (state.update_request != "None" or orbit["orbit"]["current"] != orbit["orbit"]["target"]
                or orbit["pan"]["current"] != orbit["pan"]["target"] or orbit["zoom"]["current"] != orbit["zoom"]["target"]):
            state = session.settle(state, 0).state
        target = require_one(session, args.target, resolve(session, args.target))
        reply = locate_target(session, target, state, finish_bounds(start_bounds(session)))
        if args.json:
            print(json.dumps(reply))
        else:
            rect, click = reply["rect"], reply["click"]
            values = (rect["x"], rect["y"], rect["width"], rect["height"], click["x"], click["y"])
            flags = (" clipped" if reply["clipped"] else "") + (" occluded" if reply["occluded"] else "")
            print(f"{args.target} " + " ".join(f"{value:.1f}" for value in values)
                  + f" scale {reply['scale_factor']}{flags}")
    return 0


def command_targets(args: Arguments, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> int:
    with instance(args.port, False, False, None, None, hana_shot_settings=hana_shot_settings) as brp:
        session = Session(brp)
        _ = session.start()
        print(f"camera  entity:{session.camera}")
        for tool in tool_rows(session):
            print(f"tool:{tool.kind}  {tool.definition}  id {tool.tool_id}  entity {tool.entity}")
        registered = session.registered_components
        shields = sorted(item for item in registered if item.endswith("Shield") and "<" not in item)
        with cancellation.deferred_stops():
            for path in shields:
                cancellation.check()
                rows = cancellation.interruptible(partial(brp.query, {"data": {}, "filter": {"with": [path]}}))
                if len(rows) == 1:
                    print(f"marker:{path}")
        names = sorted({
            cast(str, row["components"].get(NAME))
            for row in brp.query({"data": {"components": [NAME]}})
        })
        with cancellation.deferred_stops():
            for name in names:
                cancellation.check()
                if "::" not in name:
                    print(f"name:{name}")
    return 0


def usable_stats_shot(item: dict[str, object], since: str | None, phases: tuple[str, ...]) -> bool:
    stamp = item.get("time")
    return (
        isinstance(stamp, str)
        and (since is None or stamp >= since)
        and isinstance(item.get("mode"), str)
        and isinstance(item.get("crop"), str)
        and all(isinstance(item.get(key), (int, float)) for key in phases)
    )


def command_stats(args: Arguments) -> int:
    path = cache_directory() / "timings.jsonl"
    if not path.exists():
        print(f"no timings yet at {path}")
        return 0
    records: list[LegacySuccess | SuccessfulAttempt] = []
    failures: dict[str, int] = {}
    phases = ("resolve_ms", "move_ms", "settle_ms", "capture_ms", "crop_ms", "total_ms")
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        try:
            raw = cast(object, json.loads(line))
        except json.JSONDecodeError:
            continue
        if not isinstance(raw, dict):
            continue
        item = cast(dict[str, object], raw)
        if item.get("status") == "failure":
            cause = item.get("failure_reason")
            stamp = item.get("time")
            if isinstance(cause, str) and isinstance(stamp, str) and (not args.since or stamp >= args.since):
                failures[cause] = failures.get(cause, 0) + 1
        if "status" not in item:
            if usable_stats_shot(item, args.since, phases):
                records.append(cast(LegacySuccess, cast(object, item)))
        else:
            attempts = item.get("attempts")
            if not isinstance(attempts, list):
                continue
            for raw_attempt in cast(list[object], attempts):
                if not isinstance(raw_attempt, dict):
                    continue
                attempt = cast(dict[str, object], raw_attempt)
                if attempt.get("status") == "success" and usable_stats_shot(attempt, args.since, phases):
                    records.append(cast(SuccessfulAttempt, cast(object, attempt)))
    if not records:
        print("no shots in that span")
    else:
        print(f"{len(records)} shots since {records[0]['time'][:10]} ({path})")
        groups: dict[str, list[LegacySuccess | SuccessfulAttempt]] = {"all": records}
        for record in records:
            groups.setdefault(f"{record['mode']}/{record['crop']}", []).append(record)
        print(f"{'group':<18}{'shots':>6}" + "".join(f"{phase[:-3]:>10}" for phase in phases) + "   (median ms)")
        for group, items in groups.items():
            medians = "".join(
                f"{statistics.median(item[phase] for item in items):>10.1f}"
                for phase in phases
            )
            print(f"{group:<18}{len(items):>6}{medians}")
    for cause, count in sorted(failures.items()):
        print(f"failure {cause}: {count}")
    return 0


def command_views(args: Arguments, invocation: InProgressCaptureInvocation | None = None, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> int:
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    path = views_path(args.views_file, hana_shot_settings=hana_shot_settings)
    if args.action == "list":
        views = load_views(path, hana_shot_settings=hana_shot_settings)
        status = 0
        for name, view in views.entries.items():
            if isinstance(view, RefusedView):
                status = 2
                print(f"hana_shot: refused: {view.reason}", file=sys.stderr)
                continue
            verified = view.get("verified")
            stamp = f"{verified['sha']} {verified['date']}" if verified else "never verified"
            print(f"{name:<24}{view.get('mode', 'fit'):<11}{view.get('target', '-'):<52}{stamp}  {view.get('note', '')}")
        return status
    if args.action == "show":
        views = load_views(path, hana_shot_settings=hana_shot_settings)
        if args.name is None:
            raise Refused("views show needs a view name")
        print(format_view(args.name, views.named(args.name)), end="")
        return 0
    if args.action == "add":
        return views_add(args, path, hana_shot_settings=hana_shot_settings)
    if invocation is None:
        raise RuntimeError("views check needs an invocation")
    return views_check(args, path, invocation, hana_shot_settings=hana_shot_settings)


def views_add(args: Arguments, path: Path, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> int:
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    if args.from_current and args.face is not None:
        raise Refused("--face conflicts with --from-current camera angles; drop --from-current to store --face or drop --face")
    name = args.name or ""
    if VIEW_NAME.fullmatch(name) is None:
        raise view_name_refusal(name)
    views = load_views(path, hana_shot_settings=hana_shot_settings) if path.exists() else ViewRegistry()
    if name in views.entries and not args.replace:
        raise Refused(f"view {name} exists; pass --replace to overwrite it")
    shot = shot_from_arguments(args, hana_shot_settings=hana_shot_settings) if not args.from_current else None
    view: ViewValue = {}
    if args.target:
        view["target"] = args.target
    mode = args.mode or ("fit" if args.target else "home")
    view["mode"] = mode
    if args.from_current:
        with (
            recording_lock(args.port, "shared") if mode == "fit" else nullcontext(),
            instance(args.port, False, False, None, None, hana_shot_settings=hana_shot_settings) as brp,
        ):
            view.update(from_current(Session(brp), args, mode))
    else:
        assert shot is not None
        if mode in ("fit", "pose"):
            if isinstance(shot.orientation, TargetFace):
                view["face"] = shot.orientation.axis
            else:
                view["yaw"] = shot.yaw
                view["pitch"] = shot.pitch
        if mode == "fit":
            view["margin"] = shot.margin
        if mode == "pose":
            assert shot.radius is not None
            if shot.focus is not None:
                view["focus"] = list(shot.focus)
            view["radius"] = shot.radius
    view["crop"] = args.crop or "none"
    if args.padding:
        view["padding"] = args.padding
    if args.window:
        view["window"] = args.window
    if args.setup:
        view["setup"] = args.setup
    if args.settle:
        view["settle"] = args.settle
    if args.note:
        view["note"] = args.note
    _ = shot_from_view(name, view, hana_shot_settings=hana_shot_settings)
    views.entries[name] = view
    write_views(path, views)
    print(format_view(name, view), end="")
    return 0


def from_current(session: Session, args: Arguments, mode: str) -> ViewValue:
    """Read the live camera into a view: an absolute pose, or the fit margin that matches it."""
    hana_shot_settings = session.settings
    state = session.start()
    pose = state.pose
    view: ViewValue = {"yaw": round(pose.yaw, 6), "pitch": round(pose.pitch, 6)}
    if mode == "pose":
        view["focus"] = [round(value, 6) for value in pose.focus]
        view["radius"] = round(pose.radius, 6)
        return view
    if mode != "fit" or not args.target:
        raise Refused("--from-current takes --mode pose, or a fit view with --target")
    target = resolve_one(session, Shot(label="add", view=None, target=args.target, mode="fit", margin=hana_shot_settings.number("default_margin")))
    assert target is not None
    shot = Shot(label="add", view=None, target=args.target, mode="fit", orientation=ExplicitAngles(pose.yaw, pose.pitch), margin=hana_shot_settings.number("default_margin"))

    def radius_at(margin: float, before: CameraState) -> tuple[float, CameraState]:
        session.fit(target.entity, shot, margin)
        settled = session.settle(before, 0)
        return settled.state.pose.radius, settled.state

    max_margin = hana_shot_settings.number("max_margin")
    low, high = 0.0, max_margin
    low_radius, current = radius_at(low, state)
    high_radius, current = radius_at(high, current)
    if pose.radius <= low_radius:
        margin = low
    elif pose.radius >= high_radius:
        margin = high
    else:
        for _ in range(hana_shot_settings.whole("fit_iterations")):
            middle = (low + high) / 2
            radius, current = radius_at(middle, current)
            if radius < pose.radius:
                low = middle
            else:
                high = middle
        margin = (low + high) / 2
    _ = radius_at(margin, current)
    view["margin"] = round(margin, 4)
    if margin in (0.0, max_margin):
        print(f"hana_shot: the current distance is outside what margins 0 to {max_margin} reach; stored {margin}", file=sys.stderr)
    return view


def views_check(args: Arguments, path: Path, invocation: InProgressCaptureInvocation, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> int:
    """Shoot every view and fail any that resolves wrong, is rejected, is black, or crops empty."""
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    views = load_views(path, hana_shot_settings=hana_shot_settings)
    refusals: list[CaptureFailure] = []
    names = views.select(args.view or [], path, refusals)
    if not names:
        raise Refused(f"no views to check in {path}")
    first = shot_from_view(names[0], views.named(names[0]), hana_shot_settings=hana_shot_settings)
    invocation.shot = with_overrides(first, args, hana_shot_settings=hana_shot_settings)
    invocation.orientation = invocation.shot.orientation
    passed: list[str] = []
    with (
        nullcontext(args.out) if args.out is not None
        else build_folders.tool_folder("hana-shot-check")
    ) as out:
        with capture_instance(args, hana_shot_settings=hana_shot_settings) as session:
            sha = git_sha(path.parent, hana_shot_settings=hana_shot_settings)
            today = datetime.now().strftime("%Y-%m-%d")
            paths = output_paths(CaptureOutput.SHOT, str(out), names, hana_shot_settings=hana_shot_settings)
            for name, final in zip(names, paths, strict=True):
                view = views.named(name)
                shot = with_overrides(shot_from_view(name, view, hana_shot_settings=hana_shot_settings),
                                      args, hana_shot_settings=hana_shot_settings)
                invocation.shot = shot
                invocation.orientation = shot.orientation
                started_ns = time.time_ns()
                try:
                    result = take(session, shot, final)
                except (Refused, Failure, CaptureTimeout) as exc:
                    reason = failure_reason(exc)
                    invocation.attempts.append(failed_attempt(shot, final, reason, started_ns, str(exc)))
                    invocation.failures.append(CaptureFailure(reason, f"{name}: {exc}"))
                    if isinstance(exc, MacConsoleReadFailure):
                        if passed:
                            write_views(path, views)
                        raise
                    print(f"FAIL {name}: {exc}", file=sys.stderr)
                    continue
                window = session.last_state.size if session.last_state else (0, 0)
                try:
                    peak = brightest(result.path)
                except Failure as exc:
                    reason = failure_reason(exc)
                    invocation.attempts.append(failed_attempt(shot, result.path, reason, started_ns, str(exc)))
                    invocation.failures.append(CaptureFailure(reason, f"{name}: {exc}"))
                    print(f"FAIL {name}: {exc}", file=sys.stderr)
                    continue
                if peak < hana_shot_settings.number("black_maximum"):
                    error = f"the shot is black (brightest {peak:.3f}) at {result.path}"
                    invocation.attempts.append(failed_attempt(shot, result.path, FailureReason.BLACK_CAPTURE, started_ns, error))
                    invocation.failures.append(CaptureFailure(FailureReason.BLACK_CAPTURE, f"{name}: {error}"))
                    print(f"FAIL {name}: {error}", file=sys.stderr)
                    continue
                if result.width < 2 or result.height < 2:
                    error = f"the crop is empty ({result.width}x{result.height})"
                    invocation.attempts.append(failed_attempt(shot, result.path, FailureReason.EMPTY_CROP, started_ns, error))
                    invocation.failures.append(CaptureFailure(FailureReason.EMPTY_CROP, f"{name}: {error}"))
                    print(f"FAIL {name}: {error}", file=sys.stderr)
                    continue
                timing = timing_record(result, session.brp.port, sha, session.frame_ms, window, args.remote)
                invocation.successful_timings.append(timing)
                invocation.attempts.append({
                    **timing, "status": "success", "image_paths": [str(result.path)],
                })
                view["verified"] = {"sha": sha, "date": today}
                passed.append(name)
                print(f"PASS {name} {result.width}x{result.height} {result.phases['total_ms']:.0f} ms {result.path}")
        if passed:
            write_views(path, views)
    invocation.failures.extend(refusals)
    print(f"hana_shot: {len(passed)} passed, {len(invocation.failures)} failed; stamped {len(passed)} in {path}", file=sys.stderr)
    return 1 if invocation.failures else 0


def command_launch(args: Arguments, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> int:
    warn_detached_launch()
    state, _ = launch(args.port, args.worktree, args.binary, args.purpose, args.owner, scene=args.scene, hana_shot_settings=hana_shot_settings)
    print(json.dumps(state))
    return 0


def command_shutdown(args: Arguments, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> int:
    shutdown(args.port, hana_shot_settings=hana_shot_settings)
    return 0


def add_shot_flags(parser: argparse.ArgumentParser, *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> None:
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    _ = parser.add_argument("--target", help="selector: name:<Name>, marker:<type path>, tool:<Kind>[#n or #-n], entity:<id>")
    _ = parser.add_argument("--mode", choices=MODES)
    _ = parser.add_argument("--face", choices=FACES, help="target-local side to face in fit or pose; replaces --yaw/--pitch")
    _ = parser.add_argument("--yaw", type=float)
    _ = parser.add_argument("--pitch", type=float)
    _ = parser.add_argument(
        "--margin", type=float,
        help=(f"0 to {hana_shot_settings.number('max_margin')}; viewport fraction to reserve for a fit. "
              + "Selected targets use Hana's G margin."),
    )
    _ = parser.add_argument("--focus", help="x,y,z (pose mode)")
    _ = parser.add_argument("--radius", type=float)
    _ = parser.add_argument("--crop", choices=CROPS)
    _ = parser.add_argument("--padding", type=int)
    _ = parser.add_argument("--setup", help="Hana command to run when the target is missing")
    _ = parser.add_argument("--note")


def add_run_flags(parser: argparse.ArgumentParser, port_required: bool = True) -> None:
    _ = parser.add_argument("--port", type=int, required=port_required, default=0)
    _ = parser.add_argument(
        "--window",
        help="logical window size, such as 1280x720 (the PNG is 2560x1440 at Hana's 2x scale)",
    )
    _ = parser.add_argument("--settle", type=int, help="extra frames to wait after the camera stops")
    _ = parser.add_argument("--out", help="directory, or one .png path")
    _ = parser.add_argument("--views-file")
    _ = parser.add_argument("--launch", action="store_true", help="start a Hana on --port first")
    _ = parser.add_argument("--shutdown", action="store_true", help="stop that Hana afterwards")
    _ = parser.add_argument("--remote", help="ssh host of a Hana whose --port is tunnelled here, such as natemccoy@mac")
    _ = parser.add_argument("--worktree")
    _ = parser.add_argument("--binary")
    _ = parser.add_argument("--scene", type=Path, help=SCENE_HELP)
    _ = parser.add_argument("--purpose", default="", help="feature under test; required when launching Hana")
    _ = parser.add_argument("--owner", default="", help="unit director; defaults to the caller's unit name in staff")


class ArgumentExit(SystemExit):
    """A parser exit retaining its diagnostic for the invocation record."""

    def __init__(self, status: int, error: str) -> None:
        super().__init__(status)
        self.error: str = error


class RequestArgumentParser(argparse.ArgumentParser):
    @override
    def exit(self, status: int = 0, message: str | None = None) -> NoReturn:
        if message:
            _ = sys.stderr.write(message)
        raise ArgumentExit(status, message.strip() if message else "")


def arguments(argv: list[str], *,
    hana_shot_settings: conf.ConfigRead | UseConfiguredValue = UseConfiguredValue.CURRENT,
) -> Arguments:
    if isinstance(hana_shot_settings, UseConfiguredValue):
        hana_shot_settings = conf.read("hana_shot")
    parser = RequestArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    shot = commands.add_parser("shot", help="frame and capture one or more views")
    add_run_flags(shot)
    _ = shot.add_argument("--view", action="append", help="stored view name (repeat, or 'all')")
    _ = shot.add_argument("--hover", metavar="SELECTOR", help="show the target's hover help before capture")
    add_shot_flags(shot, hana_shot_settings=hana_shot_settings)

    record = commands.add_parser("record", help="record the primary window")
    _ = record.add_argument("--port", type=int, required=True)
    _ = record.add_argument("--seconds", type=int, required=True)
    _ = record.add_argument("--view", action="append", metavar="NAME")
    _ = record.add_argument("--out", metavar="PATH")
    _ = record.add_argument("--webp", action="store_true")

    pose = commands.add_parser("pose", help="read or set the orbit camera pose")
    _ = pose.add_argument("action", choices=("get", "set"))
    _ = pose.add_argument("--port", type=int, required=True)
    _ = pose.add_argument("--focus")
    _ = pose.add_argument("--yaw", type=float)
    _ = pose.add_argument("--pitch", type=float)
    _ = pose.add_argument("--radius", type=float)

    targets = commands.add_parser("targets", help="list selectors that resolve right now")
    _ = targets.add_argument("--port", type=int, required=True)

    locate = commands.add_parser("locate", help="print a target rectangle and a clear click point")
    _ = locate.add_argument("--port", type=int, required=True)
    _ = locate.add_argument("--target", required=True)
    _ = locate.add_argument("--json", action="store_true")

    views = commands.add_parser("views", help="list, show, add or check stored views")
    _ = views.add_argument("action", choices=("list", "show", "add", "check"))
    _ = views.add_argument("name", nargs="?")
    add_run_flags(views, port_required=False)
    _ = views.add_argument("--view", action="append", help="check only these views")
    add_shot_flags(views, hana_shot_settings=hana_shot_settings)
    _ = views.add_argument("--from-current", action="store_true")
    _ = views.add_argument("--replace", action="store_true")

    stats = commands.add_parser("stats", help="median time per phase from the timing log")
    _ = stats.add_argument("--since", help="ISO date, such as 2026-10-01")

    launch_parser = commands.add_parser("launch", help="start a Hana on a test port")
    _ = launch_parser.add_argument("--port", type=int, required=True)
    _ = launch_parser.add_argument("--worktree")
    _ = launch_parser.add_argument("--binary")
    _ = launch_parser.add_argument("--scene", type=Path, help=SCENE_HELP)
    _ = launch_parser.add_argument("--purpose", default="", help="feature under test (required)")
    _ = launch_parser.add_argument("--owner", default="", help="unit director; defaults to the caller's unit name in staff")

    shutdown_parser = commands.add_parser("shutdown", help="stop a launched Hana and remove its scratch")
    _ = shutdown_parser.add_argument("--port", type=int, required=True)

    # argparse otherwise mistakes the -x/-y/-z values for option names.
    normalized: list[str] = []
    index = 0
    while index < len(argv):
        if argv[index] == "--face" and index + 1 < len(argv) and argv[index + 1] in FACES:
            normalized.append(f"--face={argv[index + 1]}")
            index += 2
        else:
            normalized.append(argv[index])
            index += 1
    return parser.parse_args(normalized, namespace=Arguments())


def main(argv: list[str]) -> int:
    if argv[:1] == ["--mac-lock-cleared"] and len(argv) in (3, 4):
        try:
            pid = int(argv[1])
        except ValueError:
            return 2
        remote = argv[3] if len(argv) == 4 else None
        try:
            return int(not mac_lock_cleared(pid, argv[2], remote))
        except MacConsoleReadFailure as exc:
            print(f"hana_shot: {exc}", file=sys.stderr)
            return 1
    hana_shot_settings = conf.read("hana_shot")
    try:
        args = arguments(argv, hana_shot_settings=hana_shot_settings)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        if code != 0 and (argv[:1] == ["shot"] or argv[:2] == ["views", "check"]):
            port = 0
            if "--port" in argv:
                index = argv.index("--port") + 1
                if index < len(argv):
                    try:
                        port = int(argv[index])
                    except ValueError:
                        pass
            kind: Literal["shot", "views_check"] = "shot" if argv[:1] == ["shot"] else "views_check"
            error = exc.error if isinstance(exc, ArgumentExit) else "arguments refused"
            write_invocation(InProgressCaptureInvocation(
                kind=kind, failures=[CaptureFailure(FailureReason.INVALID_REQUEST, error)],
            ), port, None, code)
        return code
    handlers: dict[str, Callable[[Arguments], int]] = {
        "record": partial(command_record, settings=hana_shot_settings),
        "pose": partial(command_pose, hana_shot_settings=hana_shot_settings),
        "targets": partial(command_targets, hana_shot_settings=hana_shot_settings),
        "locate": partial(command_locate, hana_shot_settings=hana_shot_settings),
        "stats": command_stats,
        "launch": partial(command_launch, hana_shot_settings=hana_shot_settings),
        "shutdown": partial(command_shutdown, hana_shot_settings=hana_shot_settings),
    }
    invocation = (InProgressCaptureInvocation(kind="shot" if args.command == "shot" else "views_check")
                  if args.command == "shot" or args.command == "views" and args.action == "check" else None)
    if invocation is not None and args.face is not None:
        invocation.orientation = TargetFace(args.face)
    previous_term_handler = None
    exit_code = 1
    try:
        if (invocation is not None or args.command == "record") and current_thread() is main_thread():
            previous_term_handler = signal.getsignal(signal.SIGTERM)
            _ = signal.signal(signal.SIGTERM, terminate_capture)
        if args.command == "views" and args.action in ("check", "add") and args.from_current or (
            args.command == "views" and args.action == "check"
        ):
            check_port(args.port, hana_shot_settings=hana_shot_settings)
        if args.remote is not None and (args.launch or args.shutdown):
            raise Refused(f"--launch and --shutdown run a Hana on this machine only; start and stop the one on {args.remote} there")
        if args.command == "shot" and invocation is not None:
            exit_code = command_shot(args, invocation, hana_shot_settings=hana_shot_settings)
        elif args.command == "views":
            exit_code = command_views(args, invocation, hana_shot_settings=hana_shot_settings)
        else:
            exit_code = handlers[args.command](args)
    except Refused as exc:
        print(f"hana_shot: refused: {exc}", file=sys.stderr)
        exit_code = 2
        if invocation is not None and not invocation.failures:
            invocation.failures.append(CaptureFailure(failure_reason(exc), str(exc)))
    except CaptureTimeout as exc:
        print(f"hana_shot: {exc}", file=sys.stderr)
        exit_code = 3
        if invocation is not None and not invocation.failures:
            invocation.failures.append(CaptureFailure(failure_reason(exc), str(exc)))
    except Failure as exc:
        print(f"hana_shot: {exc}", file=sys.stderr)
        exit_code = 1
        if invocation is not None and not invocation.failures:
            invocation.failures.append(CaptureFailure(failure_reason(exc), str(exc)))
    except CaptureTerminated as exc:
        exit_code = exc.status
        if invocation is not None and not invocation.failures:
            invocation.failures.append(CaptureFailure(FailureReason.SHOT_FAILED, "stopped by SIGTERM"))
    except KeyboardInterrupt:
        exit_code = 130
        if invocation is not None and not invocation.failures:
            invocation.failures.append(CaptureFailure(FailureReason.SHOT_FAILED, "interrupted (Ctrl-C)"))
        raise
    except Exception as exc:
        if invocation is not None:
            invocation.failures.append(CaptureFailure(FailureReason.SHOT_FAILED, f"{type(exc).__name__}: {exc}"))
        raise
    finally:
        try:
            if invocation is not None:
                write_invocation(invocation, args.port, args.remote, exit_code)
        finally:
            if previous_term_handler is not None:
                _ = signal.signal(signal.SIGTERM, previous_term_handler)
    return exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
