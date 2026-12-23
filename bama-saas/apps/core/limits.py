"""What one signed-out visitor may cost this server.

The box is shared and small, and cars and prices are open to anyone. Three
limits keep a single address from filling it: text searches a minute, how deep
a list goes, and how long one query may run in a web request. Members keep
every page and the ordinary rate.
"""

from __future__ import annotations

from contextlib import contextmanager

from django.conf import settings
from django.db import connection, transaction
from rest_framework.exceptions import Throttled
from rest_framework.pagination import PageNumberPagination
from rest_framework.settings import api_settings
from rest_framework.throttling import AnonRateThrottle

from apps.core.api import cache_key, cached

# Counting the matches is most of a text search's cost, and it is the same for
# every page and sort order of that search.
SEARCH_COUNT_CACHE_SECONDS = 300

TOO_DEEP = ("بدون حساب کاربری تا همین‌جای فهرست نمایش داده می‌شود. "
            "برای رسیدن به خودروی موردنظر، فیلتر بیشتری بزنید یا وارد شوید.")
TOO_SLOW = ("آماده کردن این بخش بیش از حد طول کشید. "
            "فیلتر بیشتری بزنید یا کمی بعد دوباره تلاش کنید.")


class SearchThrottled(Throttled):
    """A 429 the page can show as it is, in Persian."""

    default_detail = "تعداد جست‌وجوهای شما در یک دقیقه زیاد بود."
    # Without the seconds: `Retry-After` carries them, and a sentence that
    # counts down is wrong a second later.
    extra_detail_singular = "یک دقیقه صبر کنید و دوباره جست‌وجو کنید."
    extra_detail_plural = extra_detail_singular


class SearchRateThrottle(AnonRateThrottle):
    """Text searches (`q`, read by `AdFilter.filter_q`) by a signed-out address.

    `AnonRateThrottle` never counts a member. Requests without `q` are not
    counted either, so browsing and filtering only meet the general limit.
    """

    scope = "search"

    def allow_request(self, request, view):
        if not request.query_params.get("q", "").strip():
            return True
        return super().allow_request(request, view)

    def throttle_failure(self):
        raise SearchThrottled(self.wait())


# The project's own limits plus the search one, for views that accept `q`.
SEARCH_THROTTLES = [*api_settings.DEFAULT_THROTTLE_CLASSES, SearchRateThrottle]


class PageTooDeep(Exception):
    """A signed-out reader asked past the last row they are shown."""


def check_depth(request, offset: int) -> None:
    """Counted in rows, so a small page size is not a way around it."""
    limit = settings.VISITOR_MAX_PAGES * settings.REST_FRAMEWORK["PAGE_SIZE"]
    if offset >= limit and not request.user.is_authenticated:
        raise PageTooDeep


class AdPagination(PageNumberPagination):
    def get_page_number(self, request, paginator):
        """The last step before Django counts and sorts the rows, so a refused
        page costs neither, and a repeated search is not counted again."""
        number = super().get_page_number(request, paginator)
        try:
            offset = (int(number) - 1) * paginator.per_page
        except ValueError:
            return number  # not a page at all; the paginator answers 404
        check_depth(request, offset)
        params = request.query_params
        if params.get("q", "").strip():
            key = cache_key("ads:count", {k: v for k, v in params.items()
                                          if k not in ("page", "ordering")})
            # `Paginator.count` is a cached property: this fills it in.
            paginator.count = cached(key, SEARCH_COUNT_CACHE_SECONDS,
                                     lambda: paginator.count)
        return number


@contextmanager
def statement_timeout(seconds: int):
    """A longer limit for one known-slow staff report. Read-only work only:
    everything inside shares a transaction."""
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT set_config('statement_timeout', %s, true)", [f"{seconds}s"])
        yield
