"""Resolve the production message paths before a test changes its home."""
import os


class MessagePaths:
    def __init__(self, home: str, xdg_state: str) -> None:
        default = os.path.join(home, ".local", "state")
        self.state: str = os.path.join(xdg_state or default, "message")
        self.review: str = os.path.join(default, "adhoc_review")
        self.pause_holds: str = pause_directory(self.review)


def pause_directory(review: str) -> str:
    return os.path.join(review, ".pause-holds")
