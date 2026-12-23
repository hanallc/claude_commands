"""Answer fake Herdr commands in the test process."""

from __future__ import annotations

import subprocess
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from scripts.herdr import pane_reader, fake_herdr
from scripts.lib import operation_deadline
from scripts.production.cli_fixture import invoke_cli

FAKE_HERDR = Path(fake_herdr.__file__).resolve()
# A test that checks which programs start puts this back for its own commands.
PROCESS_RUN_PROGRAM = pane_reader.run_program


@contextmanager
def fake_herdr_in_process() -> Generator[None]:
    """Run each fake Herdr command in this process; other programs still start a process.

    The fake reads the child environment that a new process would get. The deadline check
    and the prompt transport keep the real path.
    """
    def run(argv: list[str], timeout: float = pane_reader.PROGRAM_TIMEOUT_SECONDS, *,
            environment: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        if Path(argv[0]).resolve() != FAKE_HERDR or argv[3:5] == ["agent", "prompt"]:
            return PROCESS_RUN_PROGRAM(argv, timeout, environment=environment)
        try:
            _ = operation_deadline.remaining(timeout)
        except TimeoutError as error:
            raise pane_reader.HerdrLaunchRefused(f"{argv[0]}: {error}") from error
        child = pane_reader.unmarked_environment() if environment is None else pane_reader.child_environment(environment)
        return invoke_cli(fake_herdr, lambda: fake_herdr.main(argv[1:]), argv[1:], child, Path.cwd())

    with mock.patch.object(pane_reader, "run_program", new=run):
        yield
