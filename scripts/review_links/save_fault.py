"""Name the cause of a failed save. The page turns the name into words."""
from __future__ import annotations

import errno
import json
from enum import StrEnum

HEADER = "X-Save-Fault"


class SaveFault(StrEnum):
    DISK_FULL = "disk_full"
    WRITE_FAILED = "write_failed"
    # The receipt check failed. The save can already be on disk.
    CHECK_FAILED = "check_failed"
    # The Mac gives this name when natedev does not answer. The browser gives it when no reply comes.
    NO_ANSWER = "no_answer"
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
    # The browser gives these names. No reply came for this save, or for an older save that it waits for.
    "no_network": "this device has no network",
    SaveFault.NO_ANSWER: "the Studio does not answer",
    "older_save": "an earlier save is not finished yet",
    SaveFault.DISK_FULL: "the disk of the Studio is full",
    SaveFault.WRITE_FAILED: "the Studio cannot write to its disk",
}

SCRIPT = f"""const saveFaultReasons=new Map(Object.entries({json.dumps(_REASONS)}));
""" + r"""/** Name the cause. An older or newer server can give a name that this page does not know. */
function becauseOf(fault){
 return ', because '+(saveFaultReasons.get(fault) ?? 'of a fault in the Studio');
}
/** Show the status of the save and tell the user what to do. */
function notSavedText(kind,fault,stored){
 const many=kind==='words',saved='until '+(many ? 'they are' : 'it is')+' saved.';
 const stays=stored ? (many ? 'They stay' : 'It stays')+' here '+saved : 'Keep this page open '+saved;
 const what=(kind==='picture' ? 'the ' : 'your ')+kind;
 if(!fault) return 'The Studio is saving '+what+'. '+stays;
 const end=stays+(stored ? ' You do nothing.' : '');
 const verb=many ? ' are' : ' is';
 if(fault==='check_failed') return 'The Studio could not check if '+what+verb+' saved. It tries again. '+end;
 return (kind==='picture' ? 'The ' : 'Your ')+kind+verb+' not saved yet'+becauseOf(fault)+'. '+end;
}
"""
