"""Read the free disk space that the machine shows its user.

macOS counts purgeable space as free for important use, and Finder shows that number.
df and statvfs leave purgeable space out, so on the Mac they read far less free space.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys

IMPORTANT_USAGE_KEY = "NSURLVolumeAvailableCapacityForImportantUsageKey"
_IMPORTANT_USAGE_SCRIPT = (
    'function run(argv) { ObjC.import("Foundation"); '
    + f'var values = $.NSURL.fileURLWithPath(argv[0]).resourceValuesForKeysError(["{IMPORTANT_USAGE_KEY}"], null); '
    + f'return String(ObjC.unwrap(values.objectForKey("{IMPORTANT_USAGE_KEY}"))); }}'
)


def important_usage_words(path: str) -> list[str]:
    """Print the volumeAvailableCapacityForImportantUsage bytes of the volume that holds path (macOS)."""
    return ["osascript", "-l", "JavaScript", "-e", _IMPORTANT_USAGE_SCRIPT, path]


def important_usage_shell(path_word: str) -> str:
    """The same reading as a shell command; path_word is a shell word, such as '"$HOME"'."""
    return shlex.join(important_usage_words("")[:-1]) + " " + path_word


def free_bytes(path: str) -> int:
    """Read free bytes: the important-usage number on macOS, statvfs elsewhere."""
    if sys.platform != "darwin":
        stat = os.statvfs(path)
        return stat.f_bavail * stat.f_frsize
    result = subprocess.run(important_usage_words(path), capture_output=True, text=True, check=False)
    reading = result.stdout.strip()
    if result.returncode != 0 or not reading.isdecimal():
        raise OSError(f"cannot read the free space of {path}: {result.stderr.strip() or reading or 'no output'}")
    return int(reading)
