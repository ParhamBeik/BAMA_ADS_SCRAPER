"""Request-level concerns: a ceiling on query time, and Server-Timing."""

from __future__ import annotations

import threading
import time

from django.conf import settings
from django.db import OperationalError
from django.db.backends.signals import connection_created
from django.dispatch import receiver
from django.http import HttpResponse, JsonResponse
from psycopg.errors import QueryCanceled

from apps.core.limits import TOO_SLOW

_web = threading.local()


@receiver(connection_created)
def _limit_web_connection(sender, connection, **kwargs):
    """Give a database connection opened *by a web request* a query time limit.

    PostgreSQL's own default here is no limit, so one slow query held a thread
    and a processor core until it finished. Set once per connection rather than
    per request: a web thread keeps its connection, so this costs nothing after
    the first. The worker, `manage.py` commands and the staff jobs (which run in
    a thread of their own, `apps.jobs.views._spawn`) never carry the mark.
    """
    if getattr(_web, "active", False):
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('statement_timeout', %s, false)",
                           [str(settings.WEB_STATEMENT_TIMEOUT_MS)])


class StatementTimeoutMiddleware:
    """First in the list, so whichever layer opens the connection is covered."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        _web.active = True
        try:
            return self.get_response(request)
        finally:
            _web.active = False

    def process_exception(self, request, exception):
        if not (isinstance(exception, OperationalError)
                and isinstance(exception.__cause__, QueryCanceled)):
            return None
        if request.path.startswith("/api/"):
            return JsonResponse({"detail": TOO_SLOW}, status=503)
        return HttpResponse(TOO_SLOW, status=503, content_type="text/plain; charset=utf-8")


class ServerTimingMiddleware:
    """Lightweight Server-Timing header for /api/ responses."""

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
