"""Module entrypoint for ``python -m app.migration``."""

from __future__ import annotations

import sys

from app.migration.cli import main

raise SystemExit(main(sys.argv[1:]))
