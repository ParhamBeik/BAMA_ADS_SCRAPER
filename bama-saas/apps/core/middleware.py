"""Lightweight Server-Timing header for /api/ responses."""

from __future__ import annotations

import time


class ServerTimingMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.path.startswith("/api/"):
            return self.get_response(request)
        start = time.perf_counter()
        response = self.get_response(request)
        dur_ms = (time.perf_counter() - start) * 1000
        response["Server-Timing"] = f"total;dur={dur_ms:.1f}"
        return response
