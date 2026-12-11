"""Words that a command prints as its last line, so that a reader of its result sees more than the exit status."""
from typing import Final

# The gate selected no module and ran no test. The exit status is 0, and the run is not a pass.
NO_TESTS_PREFIX: Final = "NO TESTS:"
