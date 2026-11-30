"""Read the Mac's build output places for the Disks page Mac card.

One read-only SSH call reads the free space, the df line and the size of each place.
A failed read keeps the last good read and records when the Mac did not answer.
"""
from __future__ import annotations

import re
import shlex
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import NotRequired, TypedDict

from scripts.lib import conf
from scripts.mac_test import eligibility

KIB = 1024
GIB = 1024 ** 3
# The card shows sizes in tenths of a GiB, so a folder that holds data shows at least 0.1 GiB.
SHOWN_GIB = GIB // 20
COUNT_MARK = "{count}"
# Finder's free space: the space available for important use, with the purgeable space.
IMPORTANT_FREE = ('ObjC.import("Foundation"); var v=Ref(); $.NSURL.fileURLWithPath("/").getResourceValueForKeyError('
                  'v, $.NSURLVolumeAvailableCapacityForImportantUsageKey, null); String(ObjC.unwrap(v[0]))')
DATA_VOLUME = "/System/Volumes/Data"
ENV_LIMIT = "env "
DISK_LIMIT = "disk size"
# A qcow2 header holds the virtual disk size as 8 big-endian bytes at this offset.
QCOW2_SIZE_OFFSET = 24
# sccache sizes such as 64G use binary units.
SIZE_TEXT = re.compile(r"(\d+(?:\.\d+)?)\s*([KMGT]?)i?B?", re.IGNORECASE)
UNITS = {"": 1, "K": KIB, "M": KIB ** 2, "G": KIB ** 3, "T": KIB ** 4}
MISSING = "No such file or directory"


class MacPlace(TypedDict):
    name: str
    path: str
    what: str
    # Bytes; None when the read has no access to the place.
    size: int | None
    budget: NotRequired[int]
    # A fixed limit set outside this repository, shown as "N GiB max".
    limit: NotRequired[bool]


class MacOther(TypedDict):
    count: int
    what: str
    size: int


class MacRead(TypedDict):
    read_at: float
    free: int
    total: int
    df_free: int
    need: int
    places: list[MacPlace]
    other: NotRequired[MacOther]


class MacState(TypedDict):
    good: NotRequired[MacRead]
    failed_at: NotRequired[float]
    error: NotRequired[str]


@dataclass(frozen=True)
class PlaceSetting:
    name: str
    path: str
    what: str
    budget_bytes: int | None
    # Where the read finds a fixed limit: "env NAME" or "disk size"; empty for none.
    limit: str


@dataclass(frozen=True)
class MacSettings:
    host: str
    ssh_options: tuple[str, ...]
    places: tuple[PlaceSetting, ...]
    other: tuple[PlaceSetting, ...]
    other_what: str
    need_bytes: int
    timeout_seconds: int


class MacReadError(Exception):
    """The Mac did not answer, or its answer could not be read."""


Runner = Callable[[Sequence[str], int], subprocess.CompletedProcess[str]]


def names(text: str) -> tuple[str, ...]:
    return tuple(name for name in (part.strip() for part in text.split(",")) if name)


def read_settings() -> MacSettings | None:
    """The Mac card settings, or None on a host that does not read the Mac."""
    disks = conf.read("disks")
    places = names(disks.value("mac.places", str, default="", allow_blank=True))
    if not places:
        return None
    mac_test = conf.read("mac_test")

    def optional(settings: conf.ConfigRead, key: str) -> str:
        return settings.value(key, str, default="")

    def budget(name: str) -> int | None:
        repository = optional(disks, f"mac.budget_repo.{name}")
        if not repository:
            return None
        # The same lookup as the Mac offload: the repository's own budget, else the default budget.
        own = optional(mac_test, f"mac_budget_gib.{repository}")
        return round(float(own or mac_test.text("mac_budget_gib")) * GIB)

    def place(name: str, what: str) -> PlaceSetting:
        return PlaceSetting(name, disks.text(f"mac.path.{name}"), what, budget(name), optional(disks, f"mac.limit.{name}"))

    return MacSettings(mac_test.text("host"), tuple(eligibility.mac_ssh_options()),
                       tuple(place(name, disks.text(f"mac.what.{name}")) for name in places),
                       tuple(place(name, "") for name in names(disks.value("mac.other", str, allow_blank=True))),
                       disks.text("mac.other_what"), round(mac_test.number("free_floor_gib") * GIB),
                       disks.whole("mac.timeout_seconds"))


def remote_path(path: str) -> str:
    """A shell word for a Mac path; ~/ is the Mac home folder."""
    return '"$HOME"/' + shlex.quote(path[2:]) if path.startswith("~/") else shlex.quote(path)


def read_script(settings: MacSettings) -> str:
    """The read-only shell script: one tab-separated line per value."""
    lines = [f"printf 'important\\t%s\\n' \"$(osascript -l JavaScript -e {shlex.quote(IMPORTANT_FREE)})\"",
             f"printf 'df\\t%s\\n' \"$(df -k {DATA_VOLUME} | tail -n 1)\""]
    for place in (*settings.places, *settings.other):
        path = remote_path(place.path)
        # A missing place holds nothing; a place du cannot read at all has no size.
        name = shlex.quote(place.name)
        # du prints its total last; with no total, its last error says if the place is missing or closed.
        lines.append(f"printf 'place\\t%s\\t%s\\n' {name} \"$(du -sk {path} 2>&1 | tail -n 1)\"")
        if place.limit.startswith(ENV_LIMIT):
            variable = place.limit.removeprefix(ENV_LIMIT).strip()
            lines.append(f"printf 'limit\\t%s\\t%s\\n' {name} \"${{{variable}:-}}\"")
        elif place.limit == DISK_LIMIT:
            lines.append(f"printf 'disk\\t%s\\t%s\\n' {name} "
                         + f"\"$(od -A n -t u1 -j {QCOW2_SIZE_OFFSET} -N 8 {path} 2>/dev/null)\"")
        if COUNT_MARK in place.what:
            lines.append(f"du -sk {path}/* 2>/dev/null | sed 's/^/child\\t{place.name}\\t/'")
    return "\n".join(lines)


def run_ssh(argv: Sequence[str], timeout_seconds: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout_seconds, check=False)


def parse(output: str, settings: MacSettings, read_at: float) -> MacRead:
    free: int | None = None
    total = df_free = 0
    sizes: dict[str, int | None] = {}
    limits: dict[str, int] = {}
    children: dict[str, int] = {}
    for line in output.splitlines():
        kind, _, rest = line.partition("\t")
        if kind == "important" and rest.strip().isdigit():
            free = int(rest.strip())
        elif kind == "df":
            fields = rest.split()
            if len(fields) >= 4 and fields[1].isdigit() and fields[3].isdigit():
                total, df_free = int(fields[1]) * KIB, int(fields[3]) * KIB
        elif kind == "place":
            name, _, last = rest.partition("\t")
            total_text = last.split("\t", 1)[0].strip()
            sizes[name] = int(total_text) * KIB if total_text.isdigit() else 0 if MISSING in last else None
        elif kind == "limit":
            name, _, text = rest.partition("\t")
            if (match := SIZE_TEXT.fullmatch(text.strip())) is not None:
                limits[name] = round(float(match[1]) * UNITS[match[2].upper()])
        elif kind == "disk":
            name, _, text = rest.partition("\t")
            octets = text.split()
            if len(octets) == 8 and all(octet.isdigit() for octet in octets):
                limits[name] = int.from_bytes(bytes(int(octet) for octet in octets), "big")
        elif kind == "child":
            name, _, child = rest.partition("\t")
            size = child.split("\t", 1)[0]
            if size.isdigit() and int(size) * KIB >= SHOWN_GIB:
                children[name] = children.get(name, 0) + 1
    if free is None or not total:
        raise MacReadError("the Mac answer has no free space")
    places: list[MacPlace] = []
    for setting in settings.places:
        what = setting.what.replace(COUNT_MARK, str(children.get(setting.name, 0)))
        place: MacPlace = {"name": setting.name, "path": setting.path, "what": what, "size": sizes.get(setting.name)}
        if setting.budget_bytes is not None:
            place["budget"] = setting.budget_bytes
        elif setting.name in limits:
            place["budget"], place["limit"] = limits[setting.name], True
        places.append(place)
    read: MacRead = {"read_at": read_at, "free": free, "total": total, "df_free": df_free,
                     "need": settings.need_bytes, "places": places}
    if settings.other:
        read["other"] = {"count": len(settings.other), "what": settings.other_what,
                         "size": sum(sizes.get(place.name) or 0 for place in settings.other)}
    return read


def read_mac(settings: MacSettings, runner: Runner = run_ssh, now: Callable[[], float] = time.time) -> MacRead:
    argv = ["ssh", *settings.ssh_options, settings.host, read_script(settings)]
    try:
        result = runner(argv, settings.timeout_seconds)
    except subprocess.TimeoutExpired as error:
        raise MacReadError(f"the Mac did not answer in {settings.timeout_seconds} seconds") from error
    except OSError as error:
        raise MacReadError(f"the read did not start: {error}") from error
    if result.returncode != 0:
        last = (result.stderr.strip().splitlines() or ["no output"])[-1]
        raise MacReadError(f"ssh exited {result.returncode}: {last}")
    return parse(result.stdout, settings, now())


def mac_state(previous: MacState | None, settings: MacSettings, runner: Runner = run_ssh,
              now: Callable[[], float] = time.time) -> MacState:
    """A new good read, or the last good read with the time the Mac did not answer."""
    try:
        return {"good": read_mac(settings, runner, now)}
    except MacReadError as error:
        state: MacState = {"failed_at": now(), "error": str(error)}
        if previous is not None and "good" in previous:
            state["good"] = previous["good"]
        return state
