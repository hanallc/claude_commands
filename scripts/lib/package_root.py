"""Select the process checkout through the shared startup helper."""

import importlib.util as _util
import os as _os
import sys as _sys

_helper = _sys.modules.get("_devtools_python_startup")
if _helper is None:
    # The source loader reads a compiled file that matches the source, so a gate start does not compile again.
    _startup = _os.path.join(_os.path.dirname(__file__), "python_startup/sitecustomize.py")
    _spec = _util.spec_from_file_location("_devtools_python_startup", _startup)
    assert _spec is not None and _spec.loader is not None
    _helper = _util.module_from_spec(_spec)
    _sys.modules[_helper.__name__] = _helper
    _spec.loader.exec_module(_helper)
_helper.__dict__["select_checkout"](_sys.argv)
