"""Vercel Python ASGI entry point for the RunFuel HTTP service."""
from __future__ import annotations

import sys
from pathlib import Path

# The project uses a src/ layout; expose the package to Vercel's Python runtime.
ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from runfuel.http_server import app  # noqa: E402

# Vercel's Python runtime detects the exported ASGI application.
