"""Root pytest conftest — puts the repo root on sys.path.

picnic-cli is not installed (the checkout is the runtime), so tests import
`picnic_cli` and the `tests/support` helpers by making both importable here.
"""

import os
import sys

_ROOT = os.path.dirname(os.path.abspath(__file__))
for path in (_ROOT, os.path.join(_ROOT, "tests")):
    if path not in sys.path:
        sys.path.insert(0, path)
