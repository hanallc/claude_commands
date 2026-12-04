"""Select the Hana Spot lane."""
from enum import Enum
from typing import Literal


class HanaSpotLane(Enum):
    STANDARD = "hana-gpu.hana"
    GPU_TESTS = "hana-gpu.hana.gpu_tests"


type HanaSpotLaneReading = HanaSpotLane | Literal["unresolved"]


def hana_spot_lane(*, gpu_tests: bool) -> HanaSpotLane:
    """Select the configured lane for standard Spot or GPU tests."""
    return HanaSpotLane.GPU_TESTS if gpu_tests else HanaSpotLane.STANDARD
