"""Entry point so `python3 -m picnic_cli` works (used by the ./picnic shim)."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
