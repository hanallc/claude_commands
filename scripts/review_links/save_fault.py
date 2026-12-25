"""Name the cause of a failed save. The page turns the name into words."""
from __future__ import annotations

import errno
import json
from enum import StrEnum

HEADER = "X-Save-Fault"


class SaveFault(StrEnum):
    DISK_FULL = "disk_full"
    WRITE_FAILED = "write_failed"
    OTHER = "other"


_DISK_FULL = frozenset((errno.ENOSPC, errno.EDQUOT))
_WRITE_FAILED = frozenset((errno.EACCES, errno.EPERM, errno.EROFS, errno.EIO, errno.ENOENT, errno.ENOTDIR))


def of(error: BaseException | None) -> SaveFault:
    """Name the cause of this error. An error that wraps an other error keeps it in `__cause__`."""
    while error is not None:
        if isinstance(error, OSError):
            if error.errno in _DISK_FULL:
                return SaveFault.DISK_FULL
            if error.errno in _WRITE_FAILED:
                return SaveFault.WRITE_FAILED
        error = error.__cause__
    return SaveFault.OTHER


def read(name: str | None) -> SaveFault:
    """Read the name in a reply. An older server gives none."""
    return SaveFault(name) if name in SaveFault else SaveFault.OTHER


_REASONS = {
    # The browser gives the first three names. No reply came for this save, or for an older save that it waits for.
    "no_network": "this device has no network",
    "no_answer": "the Studio does not answer",
    "older_save": "an earlier save is not finished yet",
    SaveFault.DISK_FULL: "the disk of the Studio is full",
    SaveFault.WRITE_FAILED: "the Studio cannot write to its disk",
}

SCRIPT = f"""const saveFaultReasons=new Map(Object.entries({json.dumps(_REASONS)}));
""" + r"""/** Say why the words, the answer or the picture is not saved, and what nate does. Without a fault, the save is on its way. */
function notSavedText(kind,fault,stored){
 const many=kind==='words',saved='until '+(many ? 'they are' : 'it is')+' saved.';
 // An older or newer server can give a name that this page does not know.
 const reason=fault && ', because '+(saveFaultReasons.get(fault) ?? 'of a fault in the Studio');
 return {words:'Your words are',answer:'Your answer is',picture:'The picture is'}[kind]+' not saved yet'+(reason || '')+'. '+
  (stored ? (many ? 'They stay' : 'It stays')+' here '+saved+' You do nothing.' : 'Keep this page open '+saved);
}
"""
