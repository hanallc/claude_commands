"""Print one step line of a production command: the step, its state and the detail."""
from __future__ import annotations


def report(step: str, state: str, detail: str) -> None:
    print(f"{step}: {state} — {detail}", flush=True)
