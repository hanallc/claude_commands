"""The line that an AWS gate box writes in its log when AWS will end the box.

The box program writes the line, and natedev reads it. Import no other module of this repository here.
"""
from __future__ import annotations

import json
from typing import cast

# AWS gives a Spot box a notice two minutes before it ends the box. The log push writes the notice once,
# so natedev starts the next box before AWS ends this one.
SPOT_NOTICE_PREFIX = 'Spot notice: '


def spot_notice_code(text: str) -> str:
    """Return the Spot interruption code of the AWS notice in a box log, or an empty text when the log has none."""
    for line in text.splitlines():
        if not line.startswith(SPOT_NOTICE_PREFIX):
            continue
        try:
            notice = cast(object, json.loads(line.removeprefix(SPOT_NOTICE_PREFIX)))
        except ValueError:
            continue
        if isinstance(notice, dict):
            action = cast(dict[str, object], notice).get('action')
            return 'Server.SpotInstanceTermination' if action == 'terminate' else 'Server.SpotInstanceShutdown'
    return ''
