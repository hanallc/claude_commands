"""Give fixture children the compiled files of the checkout when the gate made them."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

# The gate compiles each module of the checkout; this one is always among them.
_PROBE = Path(__file__).with_name("conf.py")


def child_bytecode_environment(class_folder: Path) -> dict[str, str]:
    """Read the checkout's compiled files, or share one private folder in each test class.

    A private prefix hides the compiled files of the checkout and of the interpreter.
    Then each child compiles each module that it imports, again for each new source path.
    """
    if sys.pycache_prefix is None and Path(importlib.util.cache_from_source(str(_PROBE))).is_file():
        return {"PYTHONDONTWRITEBYTECODE": "1"}
    return {"PYTHONPYCACHEPREFIX": str(class_folder)}
