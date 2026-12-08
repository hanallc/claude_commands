"""Read model operation snapshots and remove operation state before process starts."""
from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple, cast

OPERATION_ENVIRONMENT = ("MODELS_LAUNCH_CONFIGURATION", "MODELS_REGISTRY_EDIT_BASE")
PROMPT_DELIVERY_ENV = "RELAUNCH_PROMPT_DELIVERY"


class CliConfiguration(NamedTuple):
    path: Path
    text: str


class UncapturedCliConfiguration(NamedTuple):
    """The caller supplied only model rows."""


class ModelOperationSnapshot(NamedTuple):
    path: Path
    text: str
    cli: CliConfiguration | UncapturedCliConfiguration
    frozen_catalog: bool


def decode_model_configuration(encoded: str) -> ModelOperationSnapshot:
    """Read the configuration that a parent operation supplied."""
    match cast(object, json.loads(encoded)):
        case [str() as path, str() as text, [str() as cli, str() as contents], bool() as frozen]:
            return ModelOperationSnapshot(Path(path), text, CliConfiguration(Path(cli), contents), frozen)
        case [str() as path, str() as text, [], bool() as frozen]:
            return ModelOperationSnapshot(Path(path), text, UncapturedCliConfiguration(), frozen)
        case [str() as path, str() as text]:
            return ModelOperationSnapshot(Path(path), text, UncapturedCliConfiguration(), False)
        case _:
            raise ValueError("invalid model configuration; start a new operation")


def agent_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """Remove operation state before an agent or server starts."""
    return {key: value for key, value in environment.items()
            if key not in (*OPERATION_ENVIRONMENT, "STAFF_OPERATION_FD")}
