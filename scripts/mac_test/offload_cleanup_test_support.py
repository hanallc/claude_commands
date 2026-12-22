"""Private copies of the existing command fixture for cleanup subjects."""

from __future__ import annotations

from copy import deepcopy
import os
from pathlib import Path
import shutil
import tempfile
from typing import ClassVar, final, override

from scripts.lib.python_startup.sitecustomize import DATACLASS_CODE_ROOT_ENV
from scripts.mac_test.offload_test_support import CommandFixture, OffloadCommandFixture


@final
class OffloadCommandSeed(OffloadCommandFixture):
    def __init__(self, tools: Path) -> None:
        super().__init__()
        self.tools = tools

    @override
    def private_tools(self) -> Path:
        return self.tools

    @override
    def start_admission(self) -> None:
        # Each test starts its own admission service after it copies the files.
        pass


class SeededCleanupFixture(OffloadCommandFixture):
    seed: ClassVar[OffloadCommandFixture]
    snapshot: ClassVar[Path]
    gates: ClassVar[tuple[str, ...]] = (
        "continue-copy", "continue-run", "continue-cleanup", "continue-probe", "finish-run",
    )

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.snapshot = Path(cls.enterClassContext(tempfile.TemporaryDirectory())) / "snapshot"
        tools = cls.tools_root
        assert tools is not None
        cls.seed = OffloadCommandSeed(tools)
        try:
            cls.seed.setUp()
            # Each test creates its own FIFOs and restores files at the original paths.
            _ = shutil.copytree(cls.seed.root, cls.snapshot, symlinks=True,
                                ignore=lambda directory, names: set(names).intersection(cls.gates)
                                if Path(directory) == cls.seed.stub_directory else ())
        finally:
            _ = cls.seed.doCleanups()

    @override
    def setUp(self) -> None:
        self.start_hang_budget()
        self.root: Path = self.seed.root
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root)
        _ = shutil.copytree(self.snapshot, self.root, symlinks=True, dirs_exist_ok=True)
        self.repository: Path = self.seed.repository
        self.unknown_directory: Path = self.seed.unknown_directory
        self.state_directory: Path = self.seed.state_directory
        self.claim_file: Path = self.seed.claim_file
        self.build_root: Path = self.seed.build_root
        self.stub_directory: Path = self.seed.stub_directory
        self.bin_directory: Path = self.seed.bin_directory
        self.config_path: Path = self.seed.config_path
        self.result_path: Path = self.seed.result_path
        self.environment: dict[str, str] = self.seed.environment.copy()
        self.environment[DATACLASS_CODE_ROOT_ENV] = str(self.private_tools() / "dataclass-code")
        self.config: dict[str, str] = self.seed.config.copy()
        self.fixture: CommandFixture = deepcopy(self.seed.fixture)
        self.start_admission()
        for name in self.gates:
            gate = self.stub_directory / name
            os.mkfifo(gate)
            descriptor = os.open(gate, os.O_RDWR | os.O_NONBLOCK)
            self.addCleanup(os.close, descriptor)
