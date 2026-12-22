"""Name the transport selected by a configured remote target."""
from dataclasses import dataclass
from pathlib import Path


# Time for setup, cleanup, and transfer of the guest result.
MAC_LINUX_TRANSFER_ALLOWANCE_SECONDS = 120


@dataclass(frozen=True)
class SshCommandTransport:
    settings: Path


@dataclass(frozen=True)
class HanaGpuNextestTransport:
    settings: Path
    host: str


@dataclass(frozen=True)
class CargoNextestTransport:
    settings: Path
    host: str


BoxTransport = HanaGpuNextestTransport | CargoNextestTransport
ExecutionTransport = SshCommandTransport | BoxTransport


def is_box_target(name: str) -> bool:
    return name in ("hana-gpu", "cargo-aws")
