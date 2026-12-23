"""Who may read what, signed out.

The declared permission is asserted, never only the status code: a request-level
check passes for the wrong reason as soon as the project default is open.
"""

import pytest
from django.conf import settings
from django.core.cache import cache
from django.urls import URLPattern, get_resolver
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated

from apps.common.contacts import HIDDEN, hide_contacts
from apps.core.models import Ad, Brand, Model

# Route names. Every API route is in exactly one of the three sets, so adding an
# endpoint without deciding who may read it fails here.
OPEN = {
    # Cars, one car, prices and trends.
    "brand-list", "brand-detail", "ad-list", "ad-detail", "cities", "model-search",
    "model-variants", "model-explore", "model-tape", "ad-similar", "listing-thumb", "listing-image",
    "ad-price-history", "fair-price", "deal-scores", "deal-score-detail",
    "market-index", "market-overview-public", "movement", "market-read",
    "affordable", "liquidity", "depreciation", "models", "ad-prediction",
    # Getting an account, or finding out you have none.
    "auth-me", "auth-register", "auth-email-available", "auth-login",
    "auth-password-reset", "auth-password-reset-confirm",
    "auth-phone-code", "auth-phone-sign-in",
}
MEMBER = {
    "markets", "movers", "turnover", "arrivals", "distribution",
    "auth-logout", "auth-logout-everywhere", "auth-password",
    "auth-phone-link-code", "auth-phone-link", "auth-account", "auth-account-code",
    "favorite-list", "favorite-detail", "watchlist-list", "watchlist-detail",
    "watchlist-digest", "alert-rule-list", "alert-rule-detail", "alert-list",
    "alert-detail", "alert-mark-read", "alert-unread-count",
}
# simplejwt declares an empty tuple: these take credentials, they hold no data.
TOKEN = {"auth-token", "auth-token-refresh", "auth-token-verify"}


def _api_routes(patterns=None, prefix=""):
    for p in patterns if patterns is not None else get_resolver().url_patterns:
        route = prefix + str(p.pattern)
        if isinstance(p, URLPattern):
            view = getattr(p.callback, "cls", None)
            if route.startswith("api/") and view and p.name != "api-root":
                yield p.name, route, view
        else:
            yield from _api_routes(p.url_patterns, route)


ROUTES = list(_api_routes())


def test_nothing_is_open_by_default():
    assert settings.REST_FRAMEWORK["DEFAULT_PERMISSION_CLASSES"] == (
        "rest_framework.permissions.IsAuthenticated",)


@pytest.mark.parametrize("name,route,view", ROUTES, ids=[f"{r[0]}-{r[1]}" for r in ROUTES])
def test_every_route_declares_who_may_call_it(name, route, view):
    declared = list(view.permission_classes)
    if name in OPEN:
        assert declared == [AllowAny], route
    elif name in MEMBER:
        assert declared == [IsAuthenticated], route
    elif name in TOKEN:
        assert declared == [], route
    else:
        assert declared == [IsAdminUser], f"{route} is in no list, so it must be staff-only"


def test_the_lists_name_real_routes():
    assert OPEN | MEMBER | TOKEN <= {name for name, _, _ in ROUTES}


@pytest.fixture
def ad(db):
    brand = Brand.objects.create(slug="b", name_fa="برند")
    return Ad.objects.create(
        code="open1", brand=brand, model=Model.objects.create(brand=brand, name_fa="مدل"),
        title="مدل", description="سالم. تماس ۰۹۱۲ ۳۴۵ ۶۷۸۹", current_price=10**9,
        price_type="lumpsum",
    )


@pytest.mark.django_db
def test_a_visitor_reads_the_ad_but_not_the_phone_number(anonymous_client, api_client, ad):
    url = f"/api/ads/{ad.code}/"
    visitor = anonymous_client.get(url)
    assert visitor.status_code == 200
    assert visitor.json()["description"] == f"سالم. تماس {HIDDEN}"
    assert "raw_payload" not in visitor.json()
    assert api_client.get(url).json()["description"] == ad.description


@pytest.mark.django_db
def test_the_shared_cache_never_mixes_a_visitor_and_a_member(anonymous_client, api_client):
    """Same entry, read in both orders: each still gets their own answer."""
    url = "/api/analytics/overview/"
    for first, second in ((anonymous_client, api_client), (api_client, anonymous_client)):
        cache.clear()
        answers = {id(c): c.get(url).json()["coverage"] for c in (first, second)}
        assert "source_blocked" in answers[id(api_client)]
        assert "source_blocked" not in answers[id(anonymous_client)]


@pytest.mark.parametrize("text", [
    "09123456789", "۰۹۱۲۳۴۵۶۷۸۹", "٠٩١٢٣٤٥٦٧٨٩", "0912 345 67 89", "0912-345-6789",
    "+989123456789", "00989123456789", "+98 912 345 6789", "9123456789", "021-88776655",
    "0096891234567", "+968 9123 4567",
    "t.me/seller_1", "https://wa.me/989123456789", "@seller_shop",
])
def test_contact_details_are_hidden(text):
    assert hide_contacts(f"تماس {text} لطفا") == f"تماس {HIDDEN} لطفا"


@pytest.mark.parametrize("text", [
    "بیمه تا 1404.05.12", "تحویل 1403 - 1404", "قیمت 1,250,000,000 تومان",
    "کارکرد 120000 کیلومتر", "کمری 2008 2009 آریزو", "قیمت 1250000000", "",
])
def test_dates_and_prices_are_left_alone(text):
    assert hide_contacts(text) == text
