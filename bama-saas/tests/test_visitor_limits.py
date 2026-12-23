"""What one signed-out address may cost the server (`apps/core/limits.py`)."""

import threading

import pytest
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import connection
from django.http import JsonResponse
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import path

from apps.core.limits import TOO_DEEP, TOO_SLOW, statement_timeout

SEARCH = "/api/ads/?q=206"


def _statuses(client, url, times):
    return [client.get(url).status_code for _ in range(times)]


# --- text searches ----------------------------------------------------------


@pytest.mark.django_db
def test_the_31st_search_in_a_minute_is_refused_for_a_visitor_only(anonymous_client, api_client):
    assert _statuses(anonymous_client, SEARCH, 30) == [200] * 30
    refused = anonymous_client.get(SEARCH)
    assert refused.status_code == 429
    assert refused.json()["detail"].startswith("تعداد جست‌وجوهای شما")
    assert int(refused["Retry-After"]) <= 60
    assert _statuses(api_client, SEARCH, 31) == [200] * 31


@pytest.mark.django_db
def test_the_deal_board_search_shares_the_same_limit(anonymous_client):
    assert _statuses(anonymous_client, SEARCH, 30) == [200] * 30
    assert anonymous_client.get("/api/analytics/deal-scores/?q=206").status_code == 429


@pytest.mark.django_db
def test_browsing_is_not_counted_as_searching(anonymous_client):
    assert _statuses(anonymous_client, "/api/ads/?ordering=mileage&q=", 40) == [200] * 40
    assert _statuses(anonymous_client, "/api/analytics/deal-scores/", 5) == [200] * 5
    assert _statuses(anonymous_client, SEARCH, 30) == [200] * 30
    # And a visitor who used up the searches can still browse.
    assert anonymous_client.get(SEARCH).status_code == 429
    assert anonymous_client.get("/api/ads/").status_code == 200


@pytest.mark.django_db
def test_paging_and_sorting_a_search_counts_its_matches_once(api_client):
    def counts(url):
        with CaptureQueriesContext(connection) as queries:
            assert api_client.get(url).status_code == 200
        return sum("COUNT(*)" in q["sql"] and "search_text" in q["sql"] for q in queries)

    assert counts(SEARCH) == 1
    assert counts(f"{SEARCH}&ordering=mileage") == 0
    assert counts(f"{SEARCH}&price_min=1") == 1, "another filter is another count"


# --- page depth -------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("url", [
    "/api/ads/?page=101", "/api/ads/?page=999999999", "/api/ads/?q=206&page=101",
    "/api/analytics/deal-scores/?limit=50&offset=5000",
    "/api/analytics/deal-scores/?limit=1&offset=5000",
])
def test_past_page_100_a_visitor_is_asked_to_narrow_the_list(anonymous_client, url):
    with CaptureQueriesContext(connection) as queries:
        answer = anonymous_client.get(url)
    assert answer.status_code == 200
    assert (answer.json()["results"], answer.json()["detail"]) == ([], TOO_DEEP)
    assert not any("ORDER BY" in q["sql"] and "search_text" in q["sql"] for q in queries)
    assert not any("COUNT(*)" in q["sql"] and "search_text" in q["sql"] for q in queries)


@pytest.mark.django_db
def test_page_100_and_members_are_not_capped(anonymous_client, api_client):
    # An empty database has no page 100, so the ordinary 404 proves it was asked.
    assert anonymous_client.get("/api/ads/?page=100").status_code == 404
    assert api_client.get("/api/ads/?page=101").status_code == 404
    assert "detail" not in api_client.get(
        "/api/analytics/deal-scores/?limit=50&offset=5000").json()


# --- query time -------------------------------------------------------------


def _sleep(seconds):
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_sleep(%s)", [seconds])


def _slow(_request):
    _sleep(5)
    return JsonResponse({"finished": True})


def _staff_job(_request):
    """The shape of `apps.jobs.views._spawn`: work in a thread of its own."""
    finished = []

    def run():
        try:
            _sleep(0.6)
            finished.append(True)
        finally:
            connection.close()

    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    return JsonResponse({"finished": bool(finished)})


def _long_report(_request):
    with statement_timeout(5):
        _sleep(0.6)
    return JsonResponse({"finished": True})


urlpatterns = [
    path("api/slow/", _slow),
    path("slow/", _slow),
    path("api/staff-job/", _staff_job),
    path("api/long-report/", _long_report),
]


@pytest.fixture
def web(settings, transactional_db):
    """A client whose requests open their own database connection."""
    settings.ROOT_URLCONF = __name__
    settings.WEB_STATEMENT_TIMEOUT_MS = 200
    connection.close()
    yield Client()
    connection.close()


def test_a_slow_query_is_cut_off_in_a_web_request(web):
    answer = web.get("/api/slow/")
    assert (answer.status_code, answer.json()) == (503, {"detail": TOO_SLOW})
    page = web.get("/slow/")
    assert (page.status_code, page.content.decode()) == (503, TOO_SLOW)


def test_a_slow_query_is_not_cut_off_in_a_command(web):
    class Slow(BaseCommand):
        def handle(self, **options):
            _sleep(0.6)
            return "finished"

    assert call_command(Slow()) == "finished"


def test_staff_jobs_and_the_long_report_are_not_cut_off(web):
    assert web.get("/api/staff-job/").json() == {"finished": True}
    assert web.get("/api/long-report/").json() == {"finished": True}
    # The longer limit ends with the report.
    assert web.get("/api/slow/").status_code == 503


def test_the_production_limit_leaves_room_for_the_slowest_page(settings):
    assert settings.WEB_STATEMENT_TIMEOUT_MS == 8000
    assert settings.MIDDLEWARE[0].endswith("StatementTimeoutMiddleware")
