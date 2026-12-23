"""Apply the current validation offset to wall time in each Python process."""
import datetime
import time
from pathlib import Path
from typing import Self, override

OFFSET = Path("/sealed/work/clock-offset")
real_time = time.time
RealDateTime = datetime.datetime


def validation_time() -> float:
    return real_time() + float(OFFSET.read_text(encoding="ascii"))


class ClockMeta(type):
    @override
    def __instancecheck__(cls, instance: object) -> bool:
        return isinstance(instance, RealDateTime)


class ValidationDateTime(RealDateTime, metaclass=ClockMeta):
    @classmethod
    @override
    def now(cls, tz: datetime.tzinfo | None = None) -> Self:
        return cls.fromtimestamp(validation_time(), tz)


setattr(time, "time", validation_time)
setattr(datetime, "datetime", ValidationDateTime)
