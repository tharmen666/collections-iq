"""Vercel Python Serverless Function entrypoint for CollectIQ v1.2 (stdlib only).

Delegates ``GET``, ``POST``, and ``OPTIONS`` requests directly to ``server.Handler``
backed by the lazily initialized singleton ``server.get_app_state()``.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server  # noqa: E402


class handler(server.Handler):
    """Vercel-compatible BaseHTTPRequestHandler delegating to CollectIQ's API router."""

    def _ensure_state(self) -> None:
        self.pf = server.get_app_state()

    def do_GET(self):
        self._ensure_state()
        if self.path in ("/api/index", "/api/index.py"):
            self.path = "/api/health"
        return super().do_GET()

    def do_POST(self):
        self._ensure_state()
        return super().do_POST()

    def do_OPTIONS(self):
        self._ensure_state()
        return super().do_OPTIONS()

