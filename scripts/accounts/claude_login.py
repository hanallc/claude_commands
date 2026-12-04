"""Define the Claude account login command and instruction."""

COMMAND = "login"


def step(label: str) -> str:
    return f"Run {label} {COMMAND} in a terminal."
