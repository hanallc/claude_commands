"""Render quota badges for the Accounts page and the console navigation."""

from enum import StrEnum

from scripts.review_links import page_frame


class QuotaLevel(StrEnum):
    NONE = "none"
    WARNING = "warning"
    URGENT = "urgent"


_ICONS = {QuotaLevel.WARNING: "triangle-alert", QuotaLevel.URGENT: "octagon-alert"}


def quota_icon(level: QuotaLevel) -> str:
    return page_frame.icon_svg(_ICONS[level])
