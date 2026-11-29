"""Module entrypoint for ``python -m app.integrations.geocoding``."""

from __future__ import annotations

import sys

from app.integrations.geocoding.cli import main

raise SystemExit(main(sys.argv[1:]))
