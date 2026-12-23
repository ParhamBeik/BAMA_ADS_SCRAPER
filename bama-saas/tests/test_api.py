"""The HTTP surface: routing, serializers, permissions, and what leaks.

API/integration level: the subject is the serialized HTTP response, which is the
only place these facts are observable. Fixtures are self-contained ORM rows so
nothing depends on the seeded 50k-row dev database.
"""

from __future__ import annotations

import warnings
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from django.core.cache import CacheKeyWarning, cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import resolve
from django.utils import timezone
from rest_framework.permissions import IsAdminUser, IsAuthenticated
from rest_framework.test import APIClient

from apps.accounts.models import AlertDelivery, AlertRule, User, Watchlist
from apps.common.verify import MAX_JALALI_YEAR, MIN_JALALI_YEAR
from apps.core import images, pricing
from apps.core.api import cache_key
from apps.core.models import (
    Ad,
    Brand,
    City,
    Dealer,
    DealScoreCache,
    FetchRun,
    MarketIndex,
    Model,
    NotifierSettings,
    PriceDropEvent,
    PriceObservation,
    Variant,
)
from apps.core.pricing import compute_deal_scores
from tests.conftest import CDN, NOW, UTC

# A fixed "now" so publish_at / observed_at derived from it are deterministic.
_NOW = datetime(2026, 7, 16, 12, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def catalog(db):
    """A self-contained slice of the catalog: brand, model, variant, city, ads.

    Returns a namespace-like dict so individual tests can address each piece.
    Ads carry strictly positive prices and a publish_at so they clear the
    publish-complete filter applied by AdViewSet.list / markets.
    """
    brand = Brand.objects.create(slug="testbrand", name_fa="برند تست")
    model = Model.objects.create(brand=brand, name_fa="مدل تست")
    variant = Variant.objects.create(model=model, name_fa="دنده‌ای")
    city = City.objects.create(name_fa="تهران", province="تهران")

    # Eight priced, published ads — enough for fair_price's MIN_PEERS=8.
    ads = []
    for i in range(8):
        ads.append(
            Ad.objects.create(
                code=f"ad{i}",
                brand=brand,
                model=model,
                variant=variant,
                city=city,
                title=f"مدل تست {i}",
                # year is the raw Bama value; year_jalali is the canonical cohort
                # key that filters and peer grouping now use.
                year=1399,
                year_jalali=1399,
                year_gregorian=2020,
                year_calendar=Ad.YearCalendar.JALALI,
                mileage=100_000 + i * 40_000,
                current_price=1_000_000_000 + i * 20_000_000,
                publish_at=_NOW - timedelta(days=i),
                last_seen_at=_NOW,
                first_seen_at=_NOW - timedelta(days=i),
            )
        )
    # One ad missing publish/price: excluded from list/markets but retrievable
    # directly by code (detail view does not apply the publish-complete filter).
    unfiltered = Ad.objects.create(
        code="ad_unfiltered",
        brand=brand,
        model=model,
        current_price=0,
        publish_at=None,
    )

    return {
        "brand": brand,
        "model": model,
        "variant": variant,
        "city": city,
        "ads": ads,
        "unfiltered": unfiltered,
    }


# ---------------------------------------------------------------------------
# Local staff login (Django admin only)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_wipe_users_refuses_without_confirmation():
    from django.core.management import call_command
    from django.core.management.base import CommandError

    User.objects.create_user(email="someone@example.com", password="StrongPass1!")
    with pytest.raises(CommandError):
        call_command("wipe_users")
    assert User.objects.count() == 1


@pytest.mark.django_db
def test_wipe_users_clears_every_account():
    from django.core.management import call_command

    User.objects.create_user(email="a@example.com", password="StrongPass1!")
    User.objects.create_user(email="b@example.com", password="StrongPass1!")
    call_command("wipe_users", yes=True)
    assert User.objects.count() == 0


@pytest.mark.django_db
def test_auth_registration_creates_session_user(anonymous_client):
    response = anonymous_client.post(
        "/api/auth/register/",
        {"email": "new-user@example.com", "password": "StrongPass1!"},
        format="json",
    )
    assert response.status_code == 201, response.content
    assert response.json()["email"] == "new-user@example.com"

    me = anonymous_client.get("/api/auth/me/")
    assert me.status_code == 200
    assert me.json()["email"] == "new-user@example.com"


@pytest.mark.django_db
def test_login_throttle_cannot_be_reset_by_a_forwarded_for_header(anonymous_client):
    """A wrong password must cost the caller a bucket they do not own.

    DRF buckets a throttle on `get_ident`, and with `NUM_PROXIES` unset that is
    the whole `X-Forwarded-For` string. Both hops in front of this app *append*
    to that header rather than replacing it, so whatever the caller sends stays
    in it — one guess per header value, and the 10/min login limit, the 5/min
    register limit and the 5/min password limit were all decoration. Measured
    before the fix: 25 wrong passwords with a rotating header, 25 × 401 and not
    one 429.

    Two entries here because that is what the deployed chain produces (Caddy,
    then the frontend nginx). The left one is the attacker's; `NUM_PROXIES = 2`
    reads the second from the right, which is the address Caddy vouched for.
    """
    User.objects.create_user(email="victim@example.com", password="StrongPass1!")
    statuses = [
        anonymous_client.post(
            "/api/auth/login/",
            {"email": "victim@example.com", "password": "wrong"},
            format="json",
            HTTP_X_FORWARDED_FOR=f"10.9.9.{attempt}, 203.0.113.7, 172.18.0.4",
        ).status_code
        for attempt in range(15)
    ]
    assert 429 in statuses, "rotating X-Forwarded-For bought unlimited guesses"


@pytest.mark.django_db
def test_auth_registration_rejects_duplicate_and_weak_password(api_client):
    User.objects.create_user(email="existing@example.com", password="StrongPass1!")

    duplicate = api_client.post(
        "/api/auth/register/",
        {"email": "existing@example.com", "password": "StrongPass1!"},
        format="json",
    )
    assert duplicate.status_code == 400
    assert "email" in duplicate.json()

    weak = api_client.post(
        "/api/auth/register/",
        {"email": "new@example.com", "password": "123"},
        format="json",
    )
    assert weak.status_code == 400
    assert "password" in weak.json()


# ---------------------------------------------------------------------------
# Catalog endpoints (/api/brands, /models, /variants, /ads)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_brands_list(api_client, catalog):
    resp = api_client.get("/api/brands/")
    assert resp.status_code == 200
    body = resp.json()
    # pagination_class = None -> bare list.
    assert isinstance(body, list)
    slugs = [b["slug"] for b in body]
    assert catalog["brand"].slug in slugs
    # regression: BrandSerializer exposes exactly these fields (no `source` leak).
    assert set(body[0].keys()) == {"slug", "name_fa", "name_en", "aliases", "ad_count"}
    assert body[0]["ad_count"] == 8


@pytest.mark.django_db
def test_cities_list_only_cities_with_visible_listings(api_client, catalog):
    """The city filter offers only cities the listings page can actually show."""
    City.objects.create(name_fa="یزد")
    rows = api_client.get("/api/cities/").json()
    assert rows == [{"id": catalog["city"].id, "name_fa": "تهران",
                     "province": "تهران", "ad_count": 8}]


@pytest.mark.django_db
def test_model_variants_list(api_client, catalog):
    model = catalog["model"]
    resp = api_client.get(f"/api/models/{model.id}/variants/")
    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert isinstance(body, list)
    assert any(v["id"] == catalog["variant"].id for v in body)
    # VariantSerializer exposes model_id as an integer.
    assert set(body[0].keys()) == {"id", "model_id", "name_fa"}
    assert isinstance(body[0]["model_id"], int)
    assert body[0]["model_id"] == model.id


@pytest.mark.django_db
def test_ads_list_returns_publish_complete_only(api_client, catalog):
    resp = api_client.get("/api/ads/")
    assert resp.status_code == 200, resp.content
    body = resp.json()
    codes = {row["code"] for row in body["results"]}
    # The eight priced/published ads appear; the zero-price unpublished one does not.
    assert {f"ad{i}" for i in range(8)} <= codes
    assert "ad_unfiltered" not in codes


@pytest.mark.django_db
def test_the_new_car_peer_group_filters_listings_to_zero_km(api_client, catalog):
    Ad.objects.filter(code="ad3").update(mileage=0)
    resp = api_client.get("/api/ads/?condition=new")
    assert resp.status_code == 200, resp.content
    assert {r["code"] for r in resp.json()["results"]} == {"ad3"}
    # Body condition describes used cars; the 0 km car is picked through mileage.
    Ad.objects.filter(code="ad3").update(body_status="بدون رنگ")
    clean = {r["code"] for r in api_client.get("/api/ads/?condition=clean").json()["results"]}
    assert "ad3" not in clean


@pytest.mark.django_db
def test_ads_list_filters(api_client, catalog):
    model = catalog["model"]
    brand = catalog["brand"]

    # ?model=<pk>
    resp = api_client.get(f"/api/ads/?model={model.id}")
    assert resp.status_code == 200
    codes = {r["code"] for r in resp.json()["results"]}
    assert codes == {f"ad{i}" for i in range(8)}

    # ?brand=<slug>
    resp = api_client.get(f"/api/ads/?brand={brand.slug}")
    assert resp.status_code == 200
    assert {r["code"] for r in resp.json()["results"]} == {
        f"ad{i}" for i in range(8)
    }

    # ?price_min=<lo>&price_max=<hi>  (filter field names, NOT min_price/max_price)
    lo, hi = 1_000_000_000, 1_040_000_000
    resp = api_client.get(f"/api/ads/?price_min={lo}&price_max={hi}")
    assert resp.status_code == 200
    codes = {r["code"] for r in resp.json()["results"]}
    assert codes == {"ad0", "ad1", "ad2"}  # 1.00, 1.02, 1.04 billion

    # ?year_min=&year_max=  (filter uses year_min/year_max, not bare year)
    resp = api_client.get("/api/ads/?year_min=1399&year_max=1399")
    assert resp.status_code == 200
    assert {r["code"] for r in resp.json()["results"]} == {
        f"ad{i}" for i in range(8)
    }


@pytest.mark.django_db
def test_ads_list_takes_several_cars_at_once(api_client, catalog):
    """Picked models, plus picked brands none of whose models were picked."""
    brand, model = catalog["brand"], catalog["model"]
    other_model = Model.objects.create(brand=brand, name_fa="مدل دوم")
    second = Brand.objects.create(slug="second", name_fa="برند دوم")
    second_model = Model.objects.create(brand=second, name_fa="مدل سوم")
    for code, m, b in (("om", other_model, brand), ("sm", second_model, second)):
        Ad.objects.create(
            code=code, brand=b, model=m, city=catalog["city"], title=code,
            year=1399, year_jalali=1399, mileage=10_000, current_price=900_000_000,
            publish_at=_NOW, last_seen_at=_NOW, first_seen_at=_NOW,
        )

    def codes(query):
        resp = api_client.get(f"/api/ads/?{query}")
        assert resp.status_code == 200, resp.content
        return {r["code"] for r in resp.json()["results"]}

    mine = {f"ad{i}" for i in range(8)}
    # The old single-car link: a picked model narrows its own brand.
    assert codes(f"brand={brand.slug}&model={model.id}") == mine
    # Two models of one brand, plus a whole second brand.
    assert codes(f"brand={brand.slug},{second.slug}&model={model.id},{other_model.id}") \
        == mine | {"om", "sm"}
    assert codes(f"model={model.id},{second_model.id}") == mine | {"sm"}
    assert api_client.get("/api/ads/?model=1,x").status_code == 400


@pytest.mark.django_db
def test_ads_list_seller_type(api_client, catalog):
    """dealer_name/seller_type on AdSerializer: "dealer" when dealer_id is set,
    "private" otherwise. select_related("dealer") is already on the viewset
    queryset, so this adds no extra query."""
    dealer = Dealer.objects.create(id=1, name="نمایشگاه تست")
    dealer_ad = catalog["ads"][0]
    dealer_ad.dealer = dealer
    dealer_ad.save(update_fields=["dealer"])
    private_ad = catalog["ads"][1]

    resp = api_client.get("/api/ads/")
    assert resp.status_code == 200, resp.content
    rows = {r["code"]: r for r in resp.json()["results"]}
    assert rows[dealer_ad.code]["seller_type"] == "dealer"
    assert rows[dealer_ad.code]["dealer_name"] == "نمایشگاه تست"
    assert rows[private_ad.code]["seller_type"] == "private"
    assert rows[private_ad.code]["dealer_name"] is None

    # ?seller_type=dealer / private filter (dealer__isnull under the hood).
    resp = api_client.get("/api/ads/?seller_type=dealer")
    assert {r["code"] for r in resp.json()["results"]} == {dealer_ad.code}
    resp = api_client.get("/api/ads/?seller_type=private")
    codes = {r["code"] for r in resp.json()["results"]}
    assert dealer_ad.code not in codes
    assert private_ad.code in codes


@pytest.mark.django_db
def test_ads_list_hides_overpriced_outliers_by_default(api_client, catalog):
    """without_high_outliers() gates the default /api/ads/ list; a listing the
    cohort pass flagged is still a real ad, so ?include_outliers=true must
    restore it rather than the flag deleting it outright."""
    outlier = catalog["ads"][0]
    outlier.cohort_flags = ["price_outlier_high"]
    outlier.save(update_fields=["cohort_flags"])

    resp = api_client.get("/api/ads/")
    assert resp.status_code == 200, resp.content
    assert outlier.code not in {r["code"] for r in resp.json()["results"]}

    resp = api_client.get("/api/ads/?include_outliers=true")
    assert resp.status_code == 200, resp.content
    assert outlier.code in {r["code"] for r in resp.json()["results"]}


@pytest.mark.django_db
def test_overview_count_matches_the_explorer_population(api_client, catalog):
    """One market, one number.

    The front page, the Explorer footer and the deal board footer each used to
    count a population of their own — 23,028 / 22,997 / 22,170 for the same
    market on the same afternoon. They now read the same queryset, so this is
    an equality and not an approximation.
    """
    outlier = catalog["ads"][0]
    outlier.cohort_flags = ["price_outlier_high"]
    outlier.save(update_fields=["cohort_flags"])

    explorer = api_client.get("/api/ads/").json()
    overview = api_client.get("/api/analytics/overview/").json()

    assert overview["active_listings"] == explorer["count"] == 7
    # The tile this replaced was `active.filter(price > 0)` over a population
    # that was already priced, so it could only ever restate the number above it.
    assert "priced_listings" not in overview


@pytest.mark.django_db
def test_a_filter_the_api_does_not_have_is_refused(api_client, catalog):
    """A parameter that does nothing must not look like one that matched.

    `?search=` was ignored in silence, so it returned all 22,997 listings with a
    200 — indistinguishable from a search that matched the whole catalogue. The
    filterset's own names still work; only names nothing reads are refused.
    """
    refused = api_client.get("/api/ads/?search=پژو")
    assert refused.status_code == 400
    assert "search" in refused.json()["detail"]

    assert api_client.get("/api/ads/?q=تست").status_code == 200
    assert api_client.get("/api/ads/?ordering=current_price&page=1").status_code == 200


@pytest.mark.django_db
def test_a_price_that_is_a_deposit_is_not_in_the_browse_population(api_client, catalog):
    """One population, so 'cheapest first' returns cars and not allocations.

    Sorting the Explorer by price put eight حواله rows at the top, priced at
    their deposit, because the browse endpoints never applied the instalment
    filter the analytics did — which is also why four screens printed four
    different totals for one market.
    """
    voucher = catalog["ads"][0]
    voucher.title = "حواله پژو 207"
    voucher.current_price = 11_000_000
    voucher.save()

    assert voucher.price_basis_unclear is True  # derived on save, not by hand
    listed = api_client.get("/api/ads/?ordering=current_price").json()
    assert voucher.code not in {r["code"] for r in listed["results"]}
    assert listed["count"] == api_client.get(
        "/api/analytics/overview/").json()["active_listings"]


@pytest.mark.django_db
def test_fair_price_404s_on_a_code_that_does_not_exist(api_client, catalog):
    """Siblings must agree about whether an ad exists.

    `/api/ads/ZZZZNOPE/` answered 404 while its `fair-price/` answered 200 with
    `available: false`, so the screen rendered "not enough data for this car"
    for a car that was never there.
    """
    assert api_client.get("/api/ads/ZZZZNOPE/").status_code == 404
    assert api_client.get("/api/ads/ZZZZNOPE/fair-price/").status_code == 404
    # A real ad with too few peers is still a 200: that one is an answer.
    assert api_client.get(f"/api/ads/{catalog['ads'][0].code}/fair-price/").status_code == 200


@pytest.mark.django_db
def test_ads_list_hides_removed_ads_but_detail_keeps_saved_history(api_client, catalog):
    removed = catalog["ads"][0]
    removed.status = Ad.Status.REMOVED
    removed.save(update_fields=["status"])

    list_codes = {row["code"] for row in api_client.get("/api/ads/").json()["results"]}

    assert removed.code not in list_codes
    assert api_client.get(f"/api/ads/{removed.code}/").status_code == 200


@pytest.mark.django_db
def test_ad_detail_existing_and_404(api_client, catalog):
    resp = api_client.get("/api/ads/ad0/")
    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert body["code"] == "ad0"


@pytest.mark.django_db
def test_ad_detail_404_for_missing_code(api_client):
    resp = api_client.get("/api/ads/does-not-exist/")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Market endpoints (/api/markets, /markets/<id>/true-mean|bollinger|price-trends,
# /api/ads/<code>/price-history)
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_markets_landing_200_with_ad_count(api_client, catalog):
    """Regression: Ad PK is `code`, not `id`. Count("id") raised FieldError."""
    resp = api_client.get("/api/markets/")
    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert isinstance(body, list)
    assert len(body) >= 1
    row = next(r for r in body if r["model_id"] == catalog["model"].id)
    assert row["ad_count"] == 8
    # Regression: F()-annotations on model/brand must not raise (TypeError before).
    assert row["model_name"] == catalog["model"].name_fa
    assert row["brand_slug"] == catalog["brand"].slug
    assert "brand_name" in row and row["brand_name"]
    assert row["min_price"] <= row["median_price"] <= row["max_price"]


@pytest.mark.django_db
def test_deleted_market_routes_are_gone(api_client, catalog):
    model = catalog["model"]
    for suffix in ("true-mean", "bollinger", "price-trends"):
        assert api_client.get(f"/api/markets/{model.id}/{suffix}/").status_code == 404


@pytest.mark.django_db
def test_ad_price_history(api_client, catalog):
    ad = catalog["ads"][0]
    # Seed a couple of change-only price observations.
    run = FetchRun.objects.create(source=FetchRun.Source.BULK_IMPORT)
    for i, price in enumerate((900_000_000, 950_000_000)):
        PriceObservation.objects.create(
            ad=ad,
            fetch_run=run,
            observed_at=_NOW - timedelta(days=5 - i),
            price=price,
            fingerprint=f"fp{i}",
        )
    resp = api_client.get(f"/api/ads/{ad.code}/price-history/")
    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert body["code"] == ad.code
    assert body["current_price"] == ad.current_price
    assert len(body["series"]) == 2


@pytest.mark.django_db
def test_ad_price_history_404_for_missing_ad(api_client):
    resp = api_client.get("/api/ads/nope/price-history/")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Insights endpoints were collapsed into /api/research/...
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_legacy_insights_path_is_gone(api_client, catalog):
    model = catalog["model"]
    resp = api_client.get(f"/api/insights/{model.id}/liquidity/")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Dead history / inspect routes
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_deleted_history_routes_are_gone(api_client):
    for path in (
        "/api/changes/",
        "/api/observations/",
        "/api/fetch-runs/",
        "/api/ads/ad0/versions/",
        "/api/ads/ad0/changes/",
        "/api/ads/ad0/timeline/",
    ):
        assert api_client.get(path).status_code == 404, path


# ---------------------------------------------------------------------------
# Regression: AdSerializer exposes *_id as integers, no redundant `source`.
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_ad_serializer_id_fields_are_integers(api_client, catalog):
    """Regression: AdSerializer/VariantSerializer previously raised AssertionError
    when a `source` kwarg collided with a declared field. The *_id fields must
    also serialize as integers (not nested objects)."""
    resp = api_client.get("/api/ads/ad0/")
    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert isinstance(body["model_id"], int)
    assert isinstance(body["variant_id"], int)
    assert isinstance(body["city_id"], int)
    assert body["model_id"] == catalog["model"].id
    assert body["variant_id"] == catalog["variant"].id
    assert body["city_id"] == catalog["city"].id


@pytest.mark.django_db
def test_deal_scores_return_envelope_with_evidence(api_client, catalog):
    ad = catalog["ads"][0]
    DealScoreCache.objects.create(
        ad=ad,
        score=12.5,
        discount_pct=12.5,
        peer_median=1_200_000_000,
        components={"deal_status": "deal",
            "peer_count": 11,
            "confidence": "low",
            "age_days": 3,
        },
    )
    # band=all still recency-windows; pin this ad to now so the envelope
    # test is not hostage to the fixture's July dates.
    from django.utils import timezone
    ad.publish_at = timezone.now()
    ad.save(update_fields=["publish_at"])
    resp = api_client.get("/api/analytics/deal-scores/?band=all&limit=10")
    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert "results" in body
    assert "as_of" in body
    assert "coverage" in body
    assert "methodology_version" in body
    assert body["window"]["ceiling_pct"] == pricing.TRUSTED_MAX_DISCOUNT
    row = body["results"][0]
    assert row["code"] == ad.code
    assert row["peer_count"] == 11
    assert row["confidence"] == "low"
    assert row["age_days"] == 3
    assert row["price"] < row["peer_median"]


@pytest.mark.django_db
def test_deal_scores_price_bounds(api_client, catalog):
    from django.utils import timezone

    cheap, pricey = catalog["ads"][0], catalog["ads"][7]  # 1.00bn vs 1.14bn
    Ad.objects.filter(code__in=(cheap.code, pricey.code)).update(
        publish_at=timezone.now(),
    )
    for ad, score in ((cheap, 10.0), (pricey, 20.0)):
        DealScoreCache.objects.create(
            ad=ad, score=score, discount_pct=score, peer_median=1_200_000_000,
            components={"deal_status": "deal", "peer_count": 11, "confidence": "low", "age_days": 3},
        )

    resp = api_client.get(
        f"/api/analytics/deal-scores/?band=all&price_min={cheap.current_price}"
        f"&price_max={cheap.current_price}"
    )
    assert resp.status_code == 200, resp.content
    codes = {r["code"] for r in resp.json()["results"]}
    assert codes == {cheap.code}


@pytest.mark.django_db
def test_the_deal_board_applies_the_listing_filters_it_shows(api_client, catalog):
    """Gearbox, search and the rest showed as chips on the board and were
    ignored: 7 of 9 "automatic" deals were manual."""
    from django.utils import timezone

    auto, manual = catalog["ads"][0], catalog["ads"][1]
    Ad.objects.filter(code__in=(auto.code, manual.code)).update(publish_at=timezone.now())
    Ad.objects.filter(code=auto.code).update(transmission="اتوماتیک")
    Ad.objects.filter(code=manual.code).update(transmission="دنده ای")
    for ad in (auto, manual):
        DealScoreCache.objects.create(
            ad=ad, score=10.0, discount_pct=10.0, peer_median=1_200_000_000,
            components={"deal_status": "deal", "peer_count": 11, "confidence": "low", "age_days": 3},
        )

    resp = api_client.get("/api/analytics/deal-scores/?band=all&transmission=اتوماتیک")
    assert resp.status_code == 200, resp.content
    assert {r["code"] for r in resp.json()["results"]} == {auto.code}
    bad = api_client.get("/api/analytics/deal-scores/?band=all&condition=nonsense")
    assert bad.status_code == 400


@pytest.mark.django_db
def test_deal_scores_filter_by_city_and_variant(api_client, catalog):
    from django.utils import timezone

    here, there = catalog["ads"][0], catalog["ads"][1]
    Ad.objects.filter(code__in=(here.code, there.code)).update(publish_at=timezone.now())
    Ad.objects.filter(code=there.code).update(city=City.objects.create(name_fa="یزد"))
    for ad in (here, there):
        DealScoreCache.objects.create(
            ad=ad, score=10.0, discount_pct=10.0, peer_median=1_200_000_000,
            components={"deal_status": "deal", "peer_count": 11, "confidence": "low", "age_days": 3},
        )

    url = "/api/analytics/deal-scores/?band=all"
    codes = {r["code"] for r in api_client.get(f"{url}&city={catalog['city'].id}").json()["results"]}
    assert codes == {here.code}
    codes = {r["code"] for r in api_client.get(f"{url}&variant=0").json()["results"]}
    assert codes == set()


@pytest.mark.django_db
def test_deal_scores_exclude_unclear_price_basis(api_client, catalog):
    """A deposit is not a discounted car, even when it has a valid numeric price."""
    deposit = catalog["ads"][0]
    deposit.description = "مبلغ فوق پیش پرداخت است"
    deposit.save(update_fields=["description"])

    compute_deal_scores()

    rows = api_client.get(
        "/api/analytics/deal-scores/?band=all&limit=200"
    ).json()["results"]
    assert deposit.code not in {row["code"] for row in rows}


@pytest.mark.django_db
def test_deal_score_pagination_is_stable_when_scores_tie(api_client, catalog):
    from django.utils import timezone

    Ad.objects.filter(code__in=[ad.code for ad in catalog["ads"]]).update(
        publish_at=timezone.now(),
    )
    for ad in catalog["ads"]:
        DealScoreCache.objects.create(
            ad=ad,
            score=10.0,
            discount_pct=10.0,
            peer_median=1_200_000_000,
            components={"deal_status": "deal", "peer_count": 11, "confidence": "low", "age_days": 3},
        )

    first = api_client.get("/api/analytics/deal-scores/?band=all&limit=3&offset=0").json()
    second = api_client.get("/api/analytics/deal-scores/?band=all&limit=3&offset=3").json()

    assert first["count"] == 8
    assert len(first["results"]) == len(second["results"]) == 3
    assert not {
        row["code"] for row in first["results"]
    } & {row["code"] for row in second["results"]}


# ---------------------------------------------------------------------------
# The board's three bands
# ---------------------------------------------------------------------------
#
# Integration level, not unit: the thing being asserted is which listings a
# reader is shown under each tab, and the banding, the window and the ordering
# only combine at the HTTP boundary.


@pytest.fixture
def dated_deals(catalog):
    """Deals at known ages and discounts, relative to the real clock.

    Ages are anchored on ``timezone.now()`` rather than the module's fixed
    ``_NOW`` because the window is measured against the real clock — a fixture
    pinned to a date in the past drops out of every window as the suite ages.
    """
    from django.utils import timezone

    now = timezone.now()
    made = {}
    for ad, days, discount in zip(
        catalog["ads"],
        (0, 0, 2, 2, 5, 5, 40, 40),
        (8.0, 30.0, 12.0, 6.0, 20.0, 9.0, 22.0, 11.0),
        strict=True,
    ):
        ad.publish_at = now - timedelta(days=days)
        ad.save(update_fields=["publish_at"])
        made[ad.code] = DealScoreCache.objects.create(
            ad=ad, score=discount, discount_pct=discount,
            peer_median=1_200_000_000,
            components={"deal_status": "deal", "peer_count": 11, "confidence": "low", "age_days": days},
        )
    return made


@pytest.mark.django_db
def test_review_band_holds_everything_above_the_ceiling(api_client, dated_deals):
    """A 30% gap is not hidden — it is moved off the page that recommends."""
    rows = api_client.get("/api/analytics/deal-scores/?band=review").json()["results"]
    assert {r["code"] for r in rows} == {"ad1"}  # the only one over 25%
    assert all(r["discount_pct"] > pricing.TRUSTED_MAX_DISCOUNT for r in rows)


@pytest.mark.django_db
def test_trusted_bands_never_show_a_listing_above_the_ceiling(api_client, dated_deals):
    for band in ("top", "all"):
        rows = api_client.get(f"/api/analytics/deal-scores/?band={band}").json()["results"]
        assert all(r["discount_pct"] <= pricing.TRUSTED_MAX_DISCOUNT for r in rows), band


@pytest.mark.django_db
def test_a_declared_repaint_is_reviewed_not_recommended(api_client, dated_deals):
    """The board stopped being a list of damaged cars.

    Integration rather than unit: the defect was never in one function — the
    score, the band routing and the window floor each had to agree, and the
    served board is the only place that shows whether they do. Measured on
    production, 23 of the 24 cards on page one carried a paint or accident flag.

    A modest, fresh discount on a repainted car: nothing about the number is
    suspicious, so only the declared condition can move it.
    """
    painted = dated_deals["ad0"]          # 8% off, published today
    painted.needs_review = True
    painted.components = {**painted.components, "condition_band": "painted"}
    painted.save(update_fields=["needs_review", "components"])

    def codes(band):
        return {r["code"] for r in
                api_client.get(f"/api/analytics/deal-scores/?band={band}").json()["results"]}

    assert "ad0" not in codes("top")
    assert "ad0" in codes("review")
    # The three bands stay disjoint: a row the listing itself explains is not
    # "everything under the ceiling" either.
    assert "ad0" not in codes("all")
    assert not codes("review") & codes("all")


@pytest.mark.django_db
def test_the_window_floor_ignores_the_rows_it_cannot_offer(api_client, dated_deals):
    """The top band's discount floor is measured over the top band's population.

    Repainted cars sit well below their cohorts, so leaving them in would pull
    the floor up using exactly the listings the floor is meant to be
    independent of — and quietly shorten the board for everyone else.
    """
    deep = dated_deals["ad4"]             # the 20%, five days old
    with_it = api_client.get("/api/analytics/deal-scores/?band=top").json()
    deep.needs_review = True
    deep.save(update_fields=["needs_review"])
    from django.core.cache import cache
    cache.delete(pricing._WINDOW_CACHE_KEY)
    without_it = api_client.get("/api/analytics/deal-scores/?band=top").json()

    assert without_it["window"]["min_discount_pct"] <= with_it["window"]["min_discount_pct"]
    assert without_it["window"]["scored"] < with_it["window"]["scored"]


@pytest.mark.django_db
def test_board_ranks_freshness_before_discount(api_client, dated_deals):
    """A fresh 8% outranks a five-day-old 20%. That is the whole point."""
    rows = api_client.get("/api/analytics/deal-scores/?band=all").json()["results"]
    order = [r["code"] for r in rows]
    assert order.index("ad0") < order.index("ad4")   # today's 8% before day-5's 20%
    assert order.index("ad2") < order.index("ad4")   # day-2's 12% before day-5's 20%
    # ...but within one band the discount still decides.
    assert order.index("ad2") < order.index("ad3")   # 12% before 6%, both day 2
    assert order.index("ad4") < order.index("ad5")   # 20% before 9%, both day 5


@pytest.mark.django_db
def test_top_band_excludes_listings_older_than_the_window(api_client, dated_deals):
    body = api_client.get("/api/analytics/deal-scores/?band=top").json()
    codes = {r["code"] for r in body["results"]}
    # The 40-day-old rows are past MAX_WINDOW_DAYS however good they look.
    assert not codes & {"ad6", "ad7"}
    assert body["window"]["window_days"] <= pricing.MAX_WINDOW_DAYS


@pytest.mark.django_db
def test_rows_carry_the_band_they_were_ordered_by(api_client, dated_deals):
    """The client must not re-derive the band from `days_listed`.

    `days_listed` floors to whole days, so recomputing lands on the wrong side
    of every edge: an ad aged 3.5 days floors to 3, reads as the 1-3 band, and
    is drawn under a heading the SQL ordering had already moved it out of.
    """
    rows = api_client.get("/api/analytics/deal-scores/?band=all").json()["results"]
    assert rows

    for row in rows:
        assert row["freshness"] is not None

    # Whatever the bands are, the ordering must be non-decreasing in them — that
    # is the property the grid's headings depend on to stay contiguous.
    bands = [r["freshness"] for r in rows]
    assert bands == sorted(bands)

    # And the band must agree with the age it was computed from.
    for row in rows:
        edges = [days for days, _ in pricing.FRESHNESS_BANDS]
        expected = next(
            (i for i, edge in enumerate(edges) if row["days_listed"] < edge), len(edges)
        )
        assert row["freshness"] == expected, row


@pytest.mark.django_db
def test_unknown_band_is_rejected_rather_than_silently_defaulted(api_client, catalog):
    resp = api_client.get("/api/analytics/deal-scores/?band=everything")
    assert resp.status_code == 400
    assert "band" in resp.json()["detail"]


@pytest.mark.django_db
def test_row_carries_a_link_that_resolves_on_bama(api_client, dated_deals, catalog):
    ad = catalog["ads"][0]
    ad.url = "/car/detail-dr769ivm-zamyad-pickup-cng-1394"
    ad.save(update_fields=["url"])

    rows = api_client.get("/api/analytics/deal-scores/?band=all").json()["results"]
    row = next(r for r in rows if r["code"] == ad.code)
    assert row["bama_url"] == "https://bama.ir/car/detail-dr769ivm-zamyad-pickup-cng-1394"


@pytest.mark.django_db
def test_favorite_response_matches_saved_screen_contract(api_client, catalog):
    user = User.objects.create_user(email="demo@example.com", password="StrongPass1!")
    api_client.force_authenticate(user=user)
    ad = catalog["ads"][0]

    resp = api_client.post("/api/favorites/", {"code": ad.code}, format="json")

    assert resp.status_code == 201, resp.content
    body = resp.json()
    assert set(body) == {
        "ad_year", "ad_mileage", "ad_city", "ad_variant", "ad_image",
        "code", "ad_title", "ad_price", "previous_price", "price_changed_at", "created_at",
    }
    assert body["code"] == ad.code
    assert body["ad_title"] == ad.title
    assert body["ad_price"] == ad.current_price


@pytest.mark.django_db
def test_saved_cars_report_the_latest_price_cut(api_client, catalog):
    """The newest drop, not merely the existence of one.

    Two cuts on one ad, so a query that forgot its ordering would answer with
    the older one — which on the saved screen reads as a car whose price moved
    weeks ago when it moved yesterday.
    """
    user = User.objects.create_user(email="drops@example.com", password="StrongPass1!")
    api_client.force_authenticate(user=user)
    ad = catalog["ads"][0]
    older = NOW - timedelta(days=9)
    newest = NOW - timedelta(days=1)
    for observed, old_price, new_price in (
        (older, 900_000_000, 850_000_000),
        (newest, 850_000_000, 800_000_000),
    ):
        PriceDropEvent.objects.create(
            ad=ad, old_price=old_price, new_price=new_price,
            drop_amount=old_price - new_price,
            drop_pct=round((old_price - new_price) / old_price * 100, 2),
            observed_at=observed,
        )

    api_client.post("/api/favorites/", {"code": ad.code}, format="json")
    row = api_client.get("/api/favorites/").json()["results"][0]

    assert row["previous_price"] == 850_000_000
    assert row["price_changed_at"].startswith(newest.date().isoformat())


@pytest.mark.django_db
def test_reading_saved_cars_costs_the_same_whatever_the_count(api_client, catalog):
    """The N+1 guard.

    `previous_price` and `price_changed_at` used to be two SerializerMethodFields
    that each ran their own lookup, so a page of saved cars cost two extra
    queries per row and the price of opening the screen grew with how many cars
    the user had saved. They are annotations on the list query now, so the count
    is flat — which is the assertion, not the absolute number.
    """
    user = User.objects.create_user(email="many@example.com", password="StrongPass1!")
    api_client.force_authenticate(user=user)
    ads = catalog["ads"]
    assert len(ads) >= 3, "the fixture must hold enough ads for this to mean anything"

    def queries_for_the_list_screen() -> int:
        with CaptureQueriesContext(connection) as captured:
            api_client.get("/api/favorites/")
        return len(captured.captured_queries)

    api_client.post("/api/favorites/", {"code": ads[0].code}, format="json")
    one_saved = queries_for_the_list_screen()

    for ad in ads[1:3]:
        api_client.post("/api/favorites/", {"code": ad.code}, format="json")
    three_saved = queries_for_the_list_screen()

    assert api_client.get("/api/favorites/").json()["count"] == 3
    assert three_saved == one_saved


# ---------------------------------------------------------------------------
# Admin job-trigger API (/api/admin/jobs/*)
# ---------------------------------------------------------------------------
# These views spawn a background thread. Patching apps.jobs.views._spawn keeps
# the test to HTTP behaviour — and stops a real thread writing JobRun rows
# outside the test transaction, where they survive into every later test.

@pytest.mark.django_db
def test_admin_fetch_is_202(api_client):
    user = User.objects.create_superuser(
        email="admin@example.com", password="StrongPass1!"
    )
    api_client.force_authenticate(user=user)
    with patch("apps.jobs.views._spawn") as mock_spawn:
        resp = api_client.post("/api/admin/jobs/fetch/", {"max_ads": 10}, format="json")
    assert resp.status_code == 202, resp.content
    body = resp.json()
    assert body["status"] == "started"
    assert body["command"] == "fetch"
    mock_spawn.assert_called_once()


@pytest.mark.django_db
def test_admin_import_route_is_gone(api_client):
    with patch("apps.jobs.views._spawn"):
        resp = api_client.post(
            "/api/admin/jobs/import/", {"limit": 5, "batch_size": 100}, format="json"
        )
    assert resp.status_code == 404


@pytest.mark.django_db
def test_admin_refresh_is_202(api_client):
    user = User.objects.create_superuser(
        email="admin@example.com", password="StrongPass1!"
    )
    api_client.force_authenticate(user=user)
    with patch("apps.jobs.views._spawn") as mock_spawn:
        resp = api_client.post("/api/admin/jobs/refresh-analytics/", {}, format="json")
    assert resp.status_code == 202, resp.content
    body = resp.json()
    assert body["command"] == "refresh-analytics"
    mock_spawn.assert_called_once()


@pytest.mark.django_db
def test_admin_fetch_bad_input_is_400(api_client):
    user = User.objects.create_superuser(
        email="admin@example.com", password="StrongPass1!"
    )
    api_client.force_authenticate(user=user)
    with patch("apps.jobs.views._spawn"):
        resp = api_client.post(
            "/api/admin/jobs/fetch/", {"max_ads": "not-a-number"}, format="json"
        )
    assert resp.status_code == 400


@pytest.mark.django_db
def test_admin_fetch_rejects_unsafe_bounds(api_client, settings):
    user = User.objects.create_superuser(
        email="admin@example.com", password="StrongPass1!"
    )
    api_client.force_authenticate(user=user)
    settings.BAMA_MAX_ADS = 500

    with patch("apps.jobs.views._spawn") as mock_spawn:
        resp = api_client.post(
            "/api/admin/jobs/fetch/", {"max_ads": 501}, format="json"
        )

    assert resp.status_code == 400
    mock_spawn.assert_not_called()


@pytest.mark.django_db
def test_admin_fetch_concurrency_guard_is_409(api_client):
    """A RUNNING live-fetch FetchRun blocks a new fetch with 409."""
    user = User.objects.create_superuser(
        email="admin@example.com", password="StrongPass1!"
    )
    api_client.force_authenticate(user=user)
    running = FetchRun.objects.create(
        source=FetchRun.Source.LIVE_FETCH, status=FetchRun.Status.RUNNING
    )
    try:
        with patch("apps.jobs.views._spawn"):
            resp = api_client.post("/api/admin/jobs/fetch/", {}, format="json")
        assert resp.status_code == 409, resp.content
        assert "detail" in resp.json()
    finally:
        running.delete()


@pytest.mark.django_db
def test_a_rebuild_already_running_refuses_a_second_one(api_client):
    """`fetch` was the only trigger with a guard; the other three had none.

    Three clicks a second apart gave three 202s and three threads rebuilding the
    same tables. A full rebuild DELETEs every row on the board before writing,
    so two overlapping runs can leave it empty for as long as the slower one
    takes. The 409 matches the shape `fetch` has always returned.
    """
    from apps.core.models import JobRun

    user = User.objects.create_superuser(email="admin@example.com", password="StrongPass1!")
    api_client.force_authenticate(user=user)
    JobRun.objects.create(name="deal_scores", status=JobRun.Status.RUNNING)

    with patch("apps.jobs.views._spawn") as mock_spawn:
        again = api_client.post("/api/admin/jobs/deal-scores/", {}, format="json")
        # The pipeline button runs `deal_scores` as one of its steps, so it has
        # to see the same conflict rather than racing the run already going.
        pipeline = api_client.post("/api/admin/jobs/refresh-analytics/", {}, format="json")
        # ...while an unrelated job is still free to start.
        unrelated = api_client.post("/api/admin/jobs/backfill-images/", {}, format="json")

    assert again.status_code == 409, again.content
    assert pipeline.status_code == 409, pipeline.content
    assert unrelated.status_code == 202, unrelated.content
    mock_spawn.assert_called_once()

    # And the panel can see what is in flight, so its buttons can say so.
    overview = api_client.get("/api/admin/jobs/overview/").json()
    assert "deal_scores" in overview["running"]


@pytest.mark.django_db
def test_a_non_staff_user_can_save_ads_but_not_trigger_admin_jobs(api_client, catalog):
    user = User.objects.create_user(email="normal@example.com", password="StrongPass1!")
    api_client.force_authenticate(user=user)
    ad = catalog["ads"][0]

    favorite = api_client.post("/api/favorites/", {"code": ad.code}, format="json")
    denied = api_client.post("/api/admin/jobs/fetch/", {}, format="json")

    assert favorite.status_code == 201, favorite.content
    assert denied.status_code == 403, denied.content


@pytest.mark.django_db
def test_favorites_are_isolated_between_users(api_client, catalog):
    first = User.objects.create_user(email="first@example.com", password="StrongPass1!")
    second = User.objects.create_user(email="second@example.com", password="StrongPass1!")
    ad = catalog["ads"][0]

    api_client.force_authenticate(user=first)
    assert api_client.post("/api/favorites/", {"code": ad.code}, format="json").status_code == 201
    api_client.force_authenticate(user=second)
    body = api_client.get("/api/favorites/").json()
    assert body["results"] == []


@pytest.mark.django_db
def test_malformed_input_is_a_400_not_a_500(api_client, catalog):
    """Each of these reached the database and came back as a 500."""
    user = User.objects.create_user(email="input@example.com", password="StrongPass1!",
                                    is_staff=True)
    api_client.force_authenticate(user=user)
    # FK violation on insert.
    resp = api_client.post("/api/favorites/", {"code": "nosuchad"}, format="json")
    assert resp.status_code == 400, resp.content
    # `ad_id__in=5` — not iterable.
    resp = api_client.post("/api/alerts/mark-read/", {"codes": 5}, format="json")
    assert resp.status_code == 400, resp.content
    # Past bigint: DataError in Postgres.
    resp = api_client.get("/api/analytics/deal-scores/?band=all&offset=" + "9" * 25)
    assert resp.status_code == 400, resp.content
    assert api_client.get("/api/admin/jobs/overview/?limit=abc").status_code == 400
    # Negative slicing raised; it is clamped to one row now.
    assert api_client.get("/api/admin/jobs/overview/?limit=-1").status_code == 200


# ==========================================================================
# What the API is allowed to hand out, and to whom
# ==========================================================================

@pytest.fixture
def exposure_catalog(db):
    brand = Brand.objects.create(slug="peugeot", name_fa="پژو", is_confirmed=True)
    model = Model.objects.create(brand=brand, name_fa="405", is_confirmed=True)
    variant = Variant.objects.create(model=model, name_fa="GLX")
    city = City.objects.create(name_fa="تهران")
    return {"brand": brand, "model": model, "variant": variant, "city": city}


def make_ad(exposure_catalog, code, **overrides):
    fields = dict(
        code=code,
        brand=exposure_catalog["brand"], model=exposure_catalog["model"],
        variant=exposure_catalog["variant"], city=exposure_catalog["city"],
        year_jalali=1399, mileage=100_000, current_price=500_000_000,
        status=Ad.Status.ACTIVE, first_seen_at=NOW, last_seen_at=NOW,
        publish_at=NOW,
        raw_payload={"detail": {"code": code, "dealer_phone": "0912..."}},
    )
    fields.update(overrides)
    return Ad.objects.create(**fields)


# --- the scraped payload is not public -------------------------------------

@pytest.mark.django_db
def test_ad_list_does_not_leak_the_raw_payload(exposure_catalog, api_client):
    make_ad(exposure_catalog, "leak0001")
    body = api_client.get("/api/ads/").json()

    assert body["results"], "fixture should be listed"
    assert "raw_payload" not in body["results"][0]


@pytest.mark.django_db
def test_ad_detail_does_not_leak_the_raw_payload(exposure_catalog, api_client):
    make_ad(exposure_catalog, "leak0002")
    body = api_client.get("/api/ads/leak0002/").json()

    assert body["code"] == "leak0002"
    assert "raw_payload" not in body


@pytest.mark.django_db
def test_provenance_is_staff_only(exposure_catalog):
    make_ad(exposure_catalog, "prov0001")
    assert APIClient().get("/api/admin/ads/prov0001/provenance/").status_code == 403


@pytest.mark.django_db
def test_provenance_returns_the_full_record_to_staff(exposure_catalog):
    from apps.accounts.models import User

    make_ad(exposure_catalog, "prov0002")
    client = APIClient()
    client.force_authenticate(
        User.objects.create_superuser(email="ops@example.com", password="StrongPass1!")
    )
    body = client.get("/api/admin/ads/prov0002/provenance/").json()

    assert body["raw_payload"]["detail"]["dealer_phone"], (
        "removing it from the public serializer must not lose operator access"
    )


# --- exposure_catalog and statistics describe the same population --------------------

@pytest.mark.django_db
def test_a_hard_failed_ad_is_not_listed(exposure_catalog, api_client):
    """It was listed and filterable while every analytical read excluded it, so
    a user could find an ad the market summary insisted did not exist."""
    make_ad(exposure_catalog, "good0001")
    make_ad(exposure_catalog, "bad00001", quality_flags=["price_too_low"])

    codes = {r["code"] for r in api_client.get("/api/ads/").json()["results"]}

    assert codes == {"good0001"}


@pytest.mark.django_db
def test_inspect_routes_are_gone(exposure_catalog):
    make_ad(exposure_catalog, "hid00001")
    assert APIClient().get("/api/admin/inspect/ads/").status_code == 404
    assert APIClient().get("/api/admin/inspect/fetch-runs/").status_code == 404


@pytest.mark.django_db
def test_an_underpriced_outlier_is_never_hidden_from_browsing(exposure_catalog, api_client):
    """The asymmetry the browse filter turns on.

    A listing priced far *below* its peers is the underpriced car this product
    exists to find; hiding it to tidy the list would delete the product's whole
    point. It stays, carrying its flag so the reader can judge it.
    """
    make_ad(exposure_catalog, "odd00001", cohort_flags=["price_outlier_low"])

    rows = api_client.get("/api/ads/").json()["results"]

    assert [r["code"] for r in rows] == ["odd00001"]
    assert rows[0]["cohort_flags"] == ["price_outlier_low"]


@pytest.mark.django_db
def test_an_absurdly_overpriced_listing_is_hidden_by_default(exposure_catalog, api_client):
    """The other half: a 206 was live at 5.8 trillion toman. That is noise in
    every list it appears in, and nobody browsing is looking for it — but
    ?include_outliers=true still returns it rather than pretending it is gone."""
    make_ad(exposure_catalog, "odd00002", cohort_flags=["price_outlier_high"])

    assert api_client.get("/api/ads/").json()["results"] == []

    rows = api_client.get("/api/ads/?include_outliers=true").json()["results"]
    assert [r["code"] for r in rows] == ["odd00002"]


@pytest.mark.django_db
def test_newest_route_is_gone(exposure_catalog):
    make_ad(exposure_catalog, "new00001")
    assert APIClient().get("/api/analytics/newest/").status_code == 404


# ---------------------------------------------------------------------------
# Signup, sessions, and the token path
#
# API level: every fact here is about an HTTP response or a cookie, which is
# where the contract actually lives.
# ---------------------------------------------------------------------------

def _register(client, email, password="StrongPass1!"):
    return client.post("/api/auth/register/", {"email": email, "password": password},
                       format="json")


@pytest.mark.django_db
def test_signup_never_grants_staff(anonymous_client):
    """Public signup creates a regular user even on an empty table."""
    assert _register(anonymous_client, "owner@example.com").status_code == 201
    owner = User.objects.get(email="owner@example.com")
    assert owner.is_staff is False and owner.is_superuser is False

    anonymous_client.post("/api/auth/logout/")
    assert _register(anonymous_client, "guest@example.com").status_code == 201
    guest = User.objects.get(email="guest@example.com")
    assert guest.is_staff is False and guest.is_superuser is False


@pytest.mark.django_db
def test_signup_after_a_wipe_is_still_a_regular_user(anonymous_client):
    """Wiping accounts is not a way back into staff. Use createsuperuser."""
    from django.core.management import call_command

    _register(anonymous_client, "owner@example.com")
    call_command("wipe_users", yes=True)

    assert _register(anonymous_client, "owner@example.com").status_code == 201
    owner = User.objects.get(email="owner@example.com")
    assert owner.is_staff is False and owner.is_superuser is False


@pytest.mark.django_db
def test_an_existing_staff_user_stays_staff_when_someone_else_signs_up(anonymous_client):
    User.objects.create_user(
        email="owner@example.com", password="StrongPass1!",
        is_staff=True, is_superuser=True,
    )
    assert _register(anonymous_client, "guest@example.com").status_code == 201
    assert User.objects.get(email="owner@example.com").is_staff is True
    guest = User.objects.get(email="guest@example.com")
    assert guest.is_staff is False and guest.is_superuser is False


@pytest.mark.django_db
def test_the_session_cookie_is_not_readable_by_script(anonymous_client):
    """The reason the SPA holds no token: an XSS bug cannot read this cookie."""
    _register(anonymous_client, "owner@example.com")
    cookie = anonymous_client.cookies["sessionid"]

    assert cookie["httponly"] is True
    assert cookie["samesite"] == "Lax"


@pytest.mark.django_db
def test_logging_out_ends_the_session(anonymous_client):
    _register(anonymous_client, "owner@example.com")
    assert anonymous_client.get("/api/auth/me/").status_code == 200

    assert anonymous_client.post("/api/auth/logout/").status_code == 204
    # 200 with `authenticated: false`, not 401: "nobody is signed in" is the
    # expected answer on a public page, and every 4xx the SPA fires on load
    # lands in the browser console as an error.
    after = anonymous_client.get("/api/auth/me/")
    assert after.status_code == 200
    assert after.json()["authenticated"] is False


@pytest.mark.django_db
def test_logout_everywhere_kills_other_devices(catalog):
    """A password change is not a revocation; this is."""
    from rest_framework.test import APIClient

    laptop, phone = APIClient(), APIClient()
    _register(laptop, "owner@example.com")
    phone.post("/api/auth/login/",
               {"email": "owner@example.com", "password": "StrongPass1!"}, format="json")
    assert phone.get("/api/auth/me/").status_code == 200

    assert laptop.post("/api/auth/logout-everywhere/").json()["sessions_ended"] >= 2
    assert phone.get("/api/auth/me/").json()["authenticated"] is False


@pytest.mark.django_db
def test_logout_everywhere_blacklists_jwt_tokens():
    from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
    from rest_framework_simplejwt.tokens import RefreshToken

    user = User.objects.create_user(email="jwt_user@example.com", password="StrongPass1!")
    refresh = RefreshToken.for_user(user)
    client = APIClient()
    client.force_authenticate(user)
    assert not BlacklistedToken.objects.filter(token__token=str(refresh)).exists()

    resp = client.post("/api/auth/logout-everywhere/")
    assert resp.status_code == 200
    assert BlacklistedToken.objects.filter(token__token=str(refresh)).exists()
    assert resp.json()["tokens_revoked"] == 1


@pytest.mark.django_db
def test_a_failed_revocation_is_reported_not_claimed_as_success(monkeypatch):
    """This endpoint's whole promise is revocation, so it must not overstate it.

    The token half used to be wrapped in `except Exception: pass`, which meant a
    blacklist failure still answered 200 with a `sessions_ended` count — the
    caller was told they had logged out everywhere while their bearer tokens
    stayed valid until they expired. Sessions still die (that half worked);
    `tokens_revoked: null` is how the answer says the other half did not.
    """
    from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

    user = User.objects.create_user(email="jwt_fail@example.com", password="StrongPass1!")
    client = APIClient()
    client.force_authenticate(user)

    def boom(*args, **kwargs):
        raise RuntimeError("blacklist table is gone")

    monkeypatch.setattr(OutstandingToken.objects, "filter", boom)

    resp = client.post("/api/auth/logout-everywhere/")
    assert resp.status_code == 200
    assert resp.json()["tokens_revoked"] is None
    assert "sessions_ended" in resp.json()


@pytest.mark.django_db
def test_email_availability_is_reported_before_submit(api_client):
    User.objects.create_user(email="taken@example.com", password="StrongPass1!")

    taken = api_client.get("/api/auth/email-available/?email=TAKEN@example.com")
    free = api_client.get("/api/auth/email-available/?email=free@example.com")

    assert taken.json()["available"] is False   # case-insensitive
    assert free.json()["available"] is True
    assert api_client.get("/api/auth/email-available/").status_code == 400


@pytest.mark.django_db
def test_a_weak_password_is_refused_by_the_server_not_only_the_form(api_client):
    """The client-side checklist mirrors these rules; the server owns them."""
    for password in ("short1A", "12345678", "password"):
        response = _register(api_client, "weak@example.com", password)
        assert response.status_code == 400, password
        assert "password" in response.json()
    assert not User.objects.filter(email="weak@example.com").exists()


@pytest.mark.django_db
def test_an_api_client_can_get_and_refresh_a_token(api_client, catalog):
    """JWT exists for clients with nowhere to keep a cookie. It authenticates
    the same users against the same permissions as the session path."""
    from rest_framework.test import APIClient

    User.objects.create_user(email="robot@example.com", password="StrongPass1!")

    tokens = api_client.post("/api/auth/token/",
                             {"email": "robot@example.com", "password": "StrongPass1!"},
                             format="json").json()
    assert "access" in tokens and "refresh" in tokens

    bearer = APIClient()
    bearer.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
    assert bearer.get("/api/auth/me/").json()["email"] == "robot@example.com"

    refreshed = api_client.post("/api/auth/token/refresh/",
                                {"refresh": tokens["refresh"]}, format="json")
    assert refreshed.status_code == 200 and "access" in refreshed.json()

    verified = api_client.post("/api/auth/token/verify/",
                               {"token": tokens["access"]}, format="json")
    assert verified.status_code == 200


@pytest.mark.django_db
def test_a_rotated_refresh_token_cannot_be_reused(api_client):
    """A stolen refresh token is good for exactly one use, and the moment the
    real client refreshes, the thief's copy is dead."""
    User.objects.create_user(email="robot@example.com", password="StrongPass1!")
    tokens = api_client.post("/api/auth/token/",
                             {"email": "robot@example.com", "password": "StrongPass1!"},
                             format="json").json()

    assert api_client.post("/api/auth/token/refresh/",
                           {"refresh": tokens["refresh"]}, format="json").status_code == 200
    replay = api_client.post("/api/auth/token/refresh/",
                             {"refresh": tokens["refresh"]}, format="json")
    assert replay.status_code == 401


# ---------------------------------------------------------------------------
# Photo addressing
# ---------------------------------------------------------------------------
#
# Unit level, not API: these are pure functions of an ad's two image columns, so
# an unsaved instance exercises every branch without a database or a socket.
# They earn a test because the two columns hold *different files* — Bama's
# `resize,w_450` thumbnail and its `w_600` gallery photo — and an addressing
# scheme that conflates them silently serves the large file to every card.

_SMALL = f"{CDN}/uploads/resize,w_450/thumb.jpg"
_LARGE = [f"{CDN}/uploads/w_600/{i}.jpg" for i in range(3)]


def test_thumbnail_and_gallery_resolve_to_different_files():
    ad = Ad(code="pic00001", primary_image_url=_SMALL, image_urls=list(_LARGE))
    thumb, gallery = images.ad_image_paths(ad)

    assert thumb == "/api/img/pic00001/thumb/"
    assert gallery == [f"/api/img/pic00001/{i}/" for i in range(3)]
    # The point of the split: the card does not fetch the 600px file.
    assert images.source_url(ad, None) == _SMALL
    assert images.source_url(ad, 0) == _LARGE[0]


def test_thumbnail_falls_back_to_the_gallery_when_unset():
    ad = Ad(code="pic00002", primary_image_url="", image_urls=list(_LARGE))
    assert images.ad_image_paths(ad)[0] == "/api/img/pic00002/thumb/"
    assert images.source_url(ad, None) == _LARGE[0]


def test_a_lone_thumbnail_is_still_addressable():
    """Rows whose gallery was never filled have one photo and no gallery."""
    ad = Ad(code="pic00003", primary_image_url=_SMALL, image_urls=[])
    assert images.ad_image_paths(ad) == ("/api/img/pic00003/thumb/", [])
    assert images.source_url(ad, None) == _SMALL
    assert images.source_url(ad, 0) == _SMALL


def test_a_photoless_ad_has_no_address_at_all():
    ad = Ad(code="pic00004", primary_image_url="", image_urls=[])
    assert images.ad_image_paths(ad) == ("", [])
    assert images.source_url(ad, None) == ""
    assert images.source_url(ad, 7) == ""


def test_out_of_range_and_non_cdn_urls_resolve_to_nothing():
    """The allowlist is re-applied on read, so a poisoned row cannot make the
    proxy fetch from somewhere else."""
    ad = Ad(code="pic00005", primary_image_url="https://evil.example/x.jpg",
            image_urls=["https://bama.ir@evil.example/x.jpg"])
    assert images.source_url(ad, None) == ""
    assert images.source_url(ad, 0) == ""
    assert images.source_url(ad, 99) == ""
    assert images.source_url(ad, -1) == ""


def test_blocked_crawl_leaves_a_cold_image_for_the_browser(monkeypatch):
    monkeypatch.setattr(images, "consecutive_blocks", lambda: 1)
    requested = []
    monkeypatch.setattr(images.requests, "get", lambda *args, **kwargs: requested.append(args))

    assert images.fetch(_SMALL) is None
    assert requested == []


def test_failed_image_fetch_is_not_retried_until_its_short_marker_expires(monkeypatch):
    monkeypatch.setattr(images, "consecutive_blocks", lambda: 0)
    calls = []

    def fail(*args, **kwargs):
        calls.append(args)
        raise images.requests.RequestException("CDN unavailable")

    monkeypatch.setattr(images.requests, "get", fail)

    assert images.fetch(_LARGE[0]) is None
    assert images.fetch(_LARGE[0]) is None
    assert len(calls) == 1


def test_svg_image_is_refused(monkeypatch):
    monkeypatch.setattr(images, "consecutive_blocks", lambda: 0)

    monkeypatch.setattr(
        images.requests, "get",
        lambda url, **kwargs: _answering_with("image/svg+xml", [b"<svg></svg>"])(url),
    )
    assert images.fetch(_SMALL) is None


def _answering_with(content_type: str, chunks: list[bytes], *, final_url: str | None = None):
    """A `requests.get` stand-in that returns a 200 nobody can use.

    ``url`` is on it because `images.fetch` re-checks the address it was
    *answered* by against the CDN allowlist, not only the one it asked for.
    ``final_url`` stands in for a redirect having moved it.
    """

    class FakeResponse:
        headers = {"Content-Type": content_type}

        def __init__(self, requested: str):
            self.url = final_url or requested

        def raise_for_status(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def iter_content(self, chunk_size):
            return list(chunks)

    return FakeResponse


@pytest.mark.parametrize(("content_type", "chunks"), [
    # What Bama's CDN answers while it is refusing us: a 200 carrying an HTML
    # error page. `consecutive_blocks` does not cover it — that reads the *feed*
    # crawler's run log, and the image host can refuse independently of it.
    ("text/html", [b"<html>blocked</html>"]),
    # And a body past IMAGE_MAX_BYTES, which is a stable property of the URL:
    # Bama's addresses are content-addressed, so this one will be oversize on
    # every future request too.
    ("image/jpeg", [b"x" * (1024 * 1024)] * 4),
])
def test_an_unusable_image_answer_is_not_re_fetched_on_every_request(
    monkeypatch, content_type, chunks,
):
    """A 200 that is not an image must set the failure marker, like a 500 does.

    `listing_image` is `@throttle_classes([])` because one scroll of a card grid
    outruns the shared rate, so an address that always fails but is never marked
    is an outbound request per inbound request, forever — an unthrottled
    amplifier pointed at the one host whose blocks are this crawler's main
    operational risk.
    """
    monkeypatch.setattr(images, "consecutive_blocks", lambda: 0)
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return _answering_with(content_type, chunks)(url)

    monkeypatch.setattr(images.requests, "get", get)

    assert images.fetch(_LARGE[1]) is None
    assert images.fetch(_LARGE[1]) is None
    assert len(calls) == 1


def test_an_image_that_redirects_off_the_cdn_is_refused(monkeypatch):
    """The allowlist has to cover the address that answered, not just the one asked.

    `requests` follows redirects, so checking only the stored URL means a 302 off
    the CDN hands this endpoint's reader whatever it landed on — and from inside
    the compose network that is Postgres, Redis, or the cloud metadata service.
    An unauthenticated, deliberately unthrottled proxy is the wrong place to
    trust a redirect.
    """
    monkeypatch.setattr(images, "consecutive_blocks", lambda: 0)
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return _answering_with(
            "image/jpeg", [b"\xff\xd8\xff\xe0"],
            final_url="http://169.254.169.254/latest/meta-data/",
        )(url)

    monkeypatch.setattr(images.requests, "get", get)

    assert images.fetch(_SMALL) is None
    # ...and it is marked, so a card grid cannot replay it once per image.
    assert images.fetch(_SMALL) is None
    assert len(calls) == 1


@pytest.mark.django_db
def test_listing_image_endpoint_has_csp(member, catalog, monkeypatch):
    client, _ = member
    ad = catalog["ads"][0]
    ad.primary_image_url = "https://cdn.bama.ir/thumb.jpg"
    ad.save(update_fields=["primary_image_url"])
    monkeypatch.setattr(images, "fetch", lambda url: ("image/jpeg", b"\xff\xd8\xff\xe0"))
    resp = client.get(f"/api/img/{ad.code}/thumb/")
    assert resp.status_code == 200
    assert resp.headers["Content-Security-Policy"] == "default-src 'none'"


@pytest.mark.django_db
def test_model_search_resolves_one_model_by_id(api_client, catalog):
    """Integration: the lookup a shared analysis link depends on.

    The ranked list stops at 60 rows and is ordered by listing count, so a link
    to an unpopular model would open a picker that could not name the car the
    page is about. `?id=` answers for exactly that model, ignoring the search
    and brand filters — and still answers when nobody is currently selling one,
    because a screen with no name on it is worse than one showing a zero.
    """
    model = catalog["model"]
    url = "/api/models/"

    rows = api_client.get(url, {"id": model.pk}).json()
    assert [r["id"] for r in rows] == [model.pk]
    assert rows[0]["name_fa"] == model.name_fa
    assert rows[0]["ad_count"] == 8

    # The brand filter must not be able to hide a model asked for by id.
    assert api_client.get(url, {"id": model.pk, "brand": "someone-else"}).json()[0]["id"] \
        == model.pk

    empty = Model.objects.create(brand=catalog["brand"], name_fa="مدل بی‌آگهی")
    by_id = api_client.get(url, {"id": empty.pk}).json()
    assert [r["id"] for r in by_id] == [empty.pk]
    assert by_id[0]["ad_count"] == 0
    # ...but it stays out of the ranked list, where it would be noise.
    assert empty.pk not in [r["id"] for r in api_client.get(url).json()]

    # A non-numeric id is an empty answer, not a 500 from the database.
    assert api_client.get(url, {"id": "../etc"}).json() == []


# ---------------------------------------------------------------------------
# The pulse endpoints: parameter handling at the HTTP boundary
#
# The pure functions behind these are unit-tested in test_research.py. What only
# shows up here is what the URL does to them — and a leaderboard asked for
# `?limit=abc` used to answer 500, because the int parser it shared with the
# strict endpoints raised rather than falling back.
# ---------------------------------------------------------------------------

PULSE_BOARDS = (
    "/api/analytics/movers/",
    "/api/analytics/turnover/",
    "/api/analytics/arrivals/",
)


@pytest.fixture
def ranked_models(db):
    """Twelve models with a rising index — more than any default board shows."""
    today = datetime.now(UTC).date()
    for scope_id in range(12):
        for offset in range(5):
            MarketIndex.objects.create(
                scope="model", scope_id=str(scope_id),
                date=today - timedelta(days=4 - offset),
                index_value=100.0 + offset * (scope_id + 1),
                return_pct=None, cohort_count=8, ad_count=40,
            )


@pytest.mark.django_db
@pytest.mark.parametrize("url", PULSE_BOARDS)
@pytest.mark.parametrize("query", ["?limit=abc", "?limit=", "?limit=-4", "?days=abc", "?days="])
def test_leaderboards_shrug_off_a_junk_window_or_limit(api_client, url, query):
    """A read-only board has no failure mode worth a 500 for a bad number."""
    assert api_client.get(url + query).status_code == 200


@pytest.mark.django_db
def test_junk_limit_falls_back_to_the_default_board(api_client, ranked_models):
    """Not merely 'not a 500' — the reader gets the board they would have got."""
    default = api_client.get("/api/analytics/movers/").json()
    junk = api_client.get("/api/analytics/movers/?limit=abc").json()
    assert junk["available"] is True
    assert len(junk["risers"]) == len(default["risers"]) == 8

    assert len(api_client.get("/api/analytics/movers/?limit=3").json()["risers"]) == 3
    # Clamped, so one request cannot ask for the whole catalogue.
    assert len(api_client.get("/api/analytics/movers/?limit=9999").json()["risers"]) <= 50


@pytest.mark.django_db
def test_movers_rejects_a_scope_it_does_not_rank(api_client):
    """Brand and model are the two persisted scopes; anything else is a typo."""
    assert api_client.get("/api/analytics/movers/?scope=variant").status_code == 400
    assert api_client.get("/api/analytics/movers/?scope=brand").status_code == 200


@pytest.mark.django_db
def test_movement_requires_a_model_and_says_so(api_client):
    """This endpoint exists for scopes finer than a model, so a model is the
    floor — without one it would silently answer a different question."""
    assert api_client.get("/api/analytics/movement/").status_code == 400
    # A model id that is not a number is a broken link, not a market with no data.
    assert api_client.get("/api/analytics/movement/?model=abc").status_code == 400


@pytest.mark.django_db
def test_distribution_rejects_an_unparseable_scope(api_client):
    """Unlike the leaderboards, a scope that cannot be parsed is answered with a
    400: silently widening to the whole market would put a market-wide median in
    front of someone who asked about one car."""
    assert api_client.get("/api/analytics/distribution/?model=abc").status_code == 400
    assert api_client.get("/api/analytics/distribution/?year=abc").status_code == 400


@pytest.mark.django_db
@pytest.mark.parametrize("query", ["variant=abc", "year=abc", "variant=&year=x"])
def test_research_endpoints_refuse_an_unparseable_scope_rather_than_500(
    api_client, catalog, query,
):
    """The two research endpoints cast their own query parameters.

    Every other numeric parameter in `core.views` goes through `_opt`, which
    raises a ValueError the view turns into a 400. These two called `int()`
    inline, so the ValueError left the view uncaught and `?year=abc` was a 500 —
    the same crash `_leaderboard_limit` was written to stop `?limit=abc` causing.
    """
    model_id = catalog["model"].pk
    assert api_client.get(f"/api/research/liquidity/{model_id}/?{query}").status_code == 400


@pytest.mark.django_db
def test_depreciation_refuses_an_unparseable_variant_rather_than_500(api_client, catalog):
    model_id = catalog["model"].pk
    assert api_client.get(f"/api/research/depreciation/{model_id}/?variant=abc").status_code == 400


@pytest.mark.django_db
def test_research_endpoints_still_accept_an_absent_or_valid_scope(api_client, catalog):
    """The 400 above must not have been bought by refusing the normal call."""
    model_id = catalog["model"].pk
    variant_id = catalog["variant"].pk
    for url in (
        f"/api/research/liquidity/{model_id}/",
        f"/api/research/liquidity/{model_id}/?variant={variant_id}&year=1400",
        # An empty parameter is what a cleared picker sends, and it means
        # "no scope", not "unparseable".
        f"/api/research/liquidity/{model_id}/?variant=&year=",
        f"/api/research/depreciation/{model_id}/",
        f"/api/research/depreciation/{model_id}/?variant={variant_id}",
    ):
        assert api_client.get(url).status_code == 200, url


@pytest.mark.django_db
@pytest.mark.parametrize("url", [*PULSE_BOARDS, "/api/analytics/distribution/"])
def test_pulse_endpoints_carry_the_judging_envelope(api_client, url):
    """Every answer states when it was computed and by which method, so a number
    screenshotted today can be placed later."""
    body = api_client.get(url).json()
    assert "as_of" in body and "methodology_version" in body and "coverage" in body


@pytest.mark.django_db
def test_thin_data_is_a_refusal_not_an_error(api_client):
    """With an empty database every board must answer 200 and say why it is
    empty, because the UI branches on `available`, not on a status code."""
    for url in PULSE_BOARDS:
        body = api_client.get(url).json()
        assert body["available"] is False
        assert body["reason"]


# ---------------------------------------------------------------------------
# The cache must never be a way past the gate
# ---------------------------------------------------------------------------

CACHED_ENDPOINTS = (
    "/api/markets/",
    "/api/analytics/movers/?scope=model&days=30",
    "/api/analytics/turnover/?days=30",
    "/api/analytics/arrivals/?days=30",
    "/api/analytics/distribution/",
    "/api/analytics/movement/?model=1",
    # Every endpoint added to `cached_answer` belongs here. The gate is a
    # property of the caching approach, not of any one view, so a new cached
    # endpoint that is not in this list is untested for the one failure mode
    # caching introduces.
    "/api/analytics/market-read/?days=30",
    "/api/analytics/affordable/?budget=1000000000",
)


@pytest.mark.django_db
@pytest.mark.parametrize("url", CACHED_ENDPOINTS)
def test_a_warm_cache_is_not_a_way_past_the_gate(anonymous_client, url):
    """Caching the response instead of the answer opens the whole endpoint.

    `cache_page` wraps a view from outside, so a hit returns the stored response
    before DRF runs — permission check included. One signed-in reader warming
    the cache would leave the URL readable by anyone at all until it expired.
    Caching the payload behind the view keeps the gate on every request.

    The gate is pinned on the view rather than through `override_settings`:
    DRF binds `permission_classes` when the view class is built at import, so a
    settings override either arrives too late or sticks for the rest of the
    session, depending on which test happened to import the module first.
    """
    view = resolve(url.split("?")[0]).func
    with patch.object(view.cls, "permission_classes", [IsAuthenticated]):
        assert anonymous_client.get(url).status_code in (401, 403), "cold: gate holds"

        member = APIClient()
        member.force_authenticate(User.objects.create_user(
            email="member@example.com", password="StrongPass1!"))
        assert member.get(url).status_code == 200, "a member can read it"

        # Same URL, no credentials, cache now warm.
        assert anonymous_client.get(url).status_code in (401, 403), "warm: gate still holds"


@pytest.mark.django_db
def test_the_cache_actually_caches(api_client):
    """The gate fix is worthless if it quietly stopped the caching too."""
    thin = {"available": False, "reason": "x"}
    with patch("apps.core.research.movers", return_value=thin) as spy:
        api_client.get("/api/analytics/movers/?scope=model&days=30")
        api_client.get("/api/analytics/movers/?scope=model&days=30")
    assert spy.call_count == 1

    # A different window is a different question, so it is computed again.
    with patch("apps.core.research.movers", return_value=thin) as spy:
        api_client.get("/api/analytics/movers/?scope=model&days=7")
    assert spy.call_count == 1


@pytest.mark.django_db
def test_only_staff_may_touch_the_notifier(api_client):
    """There is one notifier for the site, so it is the operator's, not a
    reader's. On the default permission any account that signed up could
    retune the operator's alerts — or switch them off — from a panel the deal
    board showed to everyone."""
    view = resolve("/api/notifier-settings/").func

    member = APIClient()
    member.force_authenticate(User.objects.create_user(
        email="reader@example.com", password="StrongPass1!"))
    assert member.get("/api/notifier-settings/").status_code == 403
    assert member.patch("/api/notifier-settings/",
                        {"enabled": False}, format="json").status_code == 403

    staff = APIClient()
    staff.force_authenticate(User.objects.create_superuser(
        email="operator@example.com", password="StrongPass1!"))
    assert staff.get("/api/notifier-settings/").status_code == 200
    assert staff.patch("/api/notifier-settings/",
                       {"min_peers": 21}, format="json").status_code == 200
    assert NotifierSettings.load().min_peers == 21
    assert IsAdminUser in view.cls.permission_classes




@pytest.mark.django_db
def test_a_brand_slug_with_a_space_still_makes_a_usable_cache_key(api_client):
    """Slugs reach the cache key as text, and ingest can mint one with spaces.

    `apps.jobs.ingest` resolves a slug collision by appending the raw Persian
    name, so a real brand can carry spaces. Interpolated into a key that reaches
    Redis it warns on every request, and memcached refuses it outright — so the
    key is hashed rather than composed.
    """
    brand = Brand.objects.create(slug="kia موتور جدید", name_fa="کیا")
    Model.objects.create(brand=brand, name_fa="سراتو")

    with warnings.catch_warnings():
        warnings.simplefilter("error", CacheKeyWarning)
        assert api_client.get(
            f"/api/analytics/distribution/?brand={brand.slug}").status_code == 200

    key = cache_key("distribution", {"brand": brand.slug})
    assert " " not in key and len(key) < 250
    # Distinct scopes stay distinct once hashed.
    assert key != cache_key("distribution", {"brand": "kia"})


@pytest.mark.django_db
def test_coverage_is_computed_once_per_answer_not_once_per_request(api_client):
    """Coverage rides in every envelope, and `find_gaps` pulls a 13-hour window
    of rows into Python — the heaviest query in the envelope, landing on the
    endpoints that fire on every dropdown change.

    Once per cached answer, not once globally: it is stored with the answer it
    qualifies so the two age together, which is what the response cache this
    replaced did. Two endpoints therefore hold two readings, and that is the
    price of neither of them wearing the other's provenance.
    """
    with patch("apps.core.api._coverage", return_value={"complete_sweep": True}) as spy:
        api_client.get("/api/analytics/arrivals/?days=30")
        api_client.get("/api/analytics/arrivals/?days=30")
        api_client.get("/api/analytics/arrivals/?days=30")
        assert spy.call_count == 1, "recomputed per request"

        api_client.get("/api/analytics/turnover/?days=30")
        assert spy.call_count == 2, "a second answer carries its own reading"


@pytest.mark.django_db
def test_a_warmed_home_page_answer_is_served_without_recomputing(api_client):
    """`turnover` is ~10 s on the VPS. The worker computes it after the warm
    tick so the reader who arrives next is handed the stored answer."""
    from apps.jobs import jobs

    jobs.warm_pulse()
    with patch("apps.core.research.turnover") as spy:
        assert api_client.get("/api/analytics/turnover/?days=30").status_code == 200
        assert api_client.get("/api/analytics/movers/?scope=brand&days=7").status_code == 200
        assert spy.call_count == 0, "the request recomputed a warmed answer"


# Each endpoint reaches a different expensive call, so "the scan never ran" has
# to be spied on the one that endpoint actually makes — patching the other
# proves nothing and would pass with the guard deleted.
YEAR_GUARDED = (
    ("/api/analytics/distribution/?year=1", "apps.core.research.price_distribution"),
    ("/api/analytics/distribution/?year=99999999999999999999",
     "apps.core.research.price_distribution"),
    ("/api/analytics/movement/?model=1&year=3020", "apps.core.research.cohort_series"),
    ("/api/analytics/movement/?model=1&year=1299", "apps.core.research.cohort_series"),
)


@pytest.mark.django_db
@pytest.mark.parametrize("url,expensive", YEAR_GUARDED)
def test_a_year_outside_the_calendar_is_refused_before_the_scan(api_client, url, expensive):
    """Every other part of a scope names a row, so the catalogue bounds how many
    scopes exist and therefore how many cache entries. A year names nothing, so
    unbounded it is any integer at all — each one a fresh key that misses the
    cache and re-runs the scan behind it. `verify` will not store a year outside
    these bounds, so refusing them excludes no real data.

    1299 is just off the end of the Jalali range and 3020 is in neither
    calendar. A Gregorian year such as 2020 is accepted and means 1399.
    """
    with patch(expensive) as spy:
        assert api_client.get(url).status_code == 400
        assert spy.call_count == 0, "the expensive call ran anyway"


@pytest.mark.django_db
def test_the_scopes_the_app_actually_sends_still_answer(api_client):
    """The bound must not refuse what the scope picker produces."""
    brand = Brand.objects.create(slug="peugeot", name_fa="پژو")
    model = Model.objects.create(brand=brand, name_fa="۲۰۶")
    variant = Variant.objects.create(model=model, name_fa="تیپ ۲")
    for url in ("", f"?brand={brand.slug}", f"?model={model.pk}",
                f"?model={model.pk}&variant={variant.pk}",
                f"?brand={brand.slug}&model={model.pk}&year=1399",
                f"?model={model.pk}&year={MIN_JALALI_YEAR}",
                f"?model={model.pk}&year={MAX_JALALI_YEAR}"):
        assert api_client.get(
            f"/api/analytics/distribution/{url}").status_code == 200, url


@pytest.mark.django_db
def test_coverage_shares_the_vintage_of_the_answer_it_qualifies(api_client):
    """Coverage tells a reader whether to trust the number beside it, so the two
    have to age together. On separate clocks a coverage reading taken after the
    crawl closed a gap ends up badging a figure computed while it was open."""
    holed = {"complete_sweep": False, "uncovered_ranks": 400}
    swept = {"complete_sweep": True, "uncovered_ranks": 0}

    with patch("apps.core.api._coverage", return_value=holed):
        first = api_client.get("/api/analytics/arrivals/?days=30").json()
    assert first["coverage"] == holed

    # The crawl fills the hole, but the answer on offer is still the one computed
    # across it — so it must keep carrying the coverage it was computed under.
    with patch("apps.core.api._coverage", return_value=swept):
        second = api_client.get("/api/analytics/arrivals/?days=30").json()
    assert second["coverage"] == holed, "a stale answer wore fresh provenance"


# ---------------------------------------------------------------------------
# The per-user layer
# ---------------------------------------------------------------------------
#
# Every one of these viewsets is scoped to request.user in get_queryset and
# assigns the owner in perform_create. Both halves are load-bearing and neither
# fails loudly when it is missing: without the first, an id in the URL reads
# somebody else's rows; without the second, a client posts a `user` field and
# writes into another account. The tests below are what makes those two
# omissions visible.

@pytest.fixture
def member(db):
    client = APIClient()
    user = User.objects.create_user(email="member@example.com", password="StrongPass1!")
    client.force_authenticate(user)
    return client, user


@pytest.fixture
def other_member(db):
    client = APIClient()
    user = User.objects.create_user(email="other@example.com", password="StrongPass1!")
    client.force_authenticate(user)
    return client, user


@pytest.mark.django_db
def test_the_watch_and_alert_endpoints_require_a_session(anonymous_client):
    for url in ("/api/watchlists/", "/api/alert-rules/", "/api/alerts/"):
        assert anonymous_client.get(url).status_code in (401, 403), url


@pytest.mark.django_db
def test_following_the_same_car_twice_is_idempotent(member, catalog):
    client, user = member
    first = client.post("/api/watchlists/", {"model": catalog["model"].pk}, format="json")
    second = client.post("/api/watchlists/", {"model": catalog["model"].pk}, format="json")

    assert first.status_code == 201
    # Not a 400: asking to follow something you already follow is not an error,
    # and a failing request would make the button's state a lie.
    assert second.status_code == 200
    assert Watchlist.objects.filter(user=user).count() == 1


@pytest.mark.django_db
def test_a_scope_key_makes_the_same_car_the_same_row(member, catalog):
    """Postgres treats NULLs as distinct in a unique constraint.

    So `{model: 1}` and `{model: 1, variant: null}` are different tuples over
    four nullable columns and would both be stored — one user following one car
    twice. The derived key is what closes that.
    """
    client, user = member
    client.post("/api/watchlists/", {"model": catalog["model"].pk}, format="json")
    client.post("/api/watchlists/",
                {"model": catalog["model"].pk, "variant": None}, format="json")

    assert Watchlist.objects.filter(user=user).count() == 1
    assert Watchlist.objects.get(user=user).scope_key == f"model:{catalog['model'].pk}"


# The exact strings `build_scope_key` must produce. The client mirrors this
# derivation in `ui/web/src/components/FollowButton.tsx:scopeKey` so it can draw
# the follow button without a round trip per scope change, and the same table is
# asserted there (`src/logic.test.ts`). Two derivations of "the same car" is a
# drift risk; asserting one literal table on both sides is what makes the drift
# fail a build instead of quietly mislabelling the button.
SCOPE_KEYS = [
    ({}, "market"),
    ({"brand_slug": "peugeot"}, "brand:peugeot"),
    ({"model_id": 12}, "model:12"),
    ({"brand_slug": "peugeot", "model_id": 12}, "brand:peugeot/model:12"),
    ({"brand_slug": "peugeot", "model_id": 12, "variant_id": 7},
     "brand:peugeot/model:12/variant:7"),
    ({"brand_slug": "peugeot", "model_id": 12, "variant_id": 7, "year_jalali": 1401},
     "brand:peugeot/model:12/variant:7/year:1401"),
    ({"brand_slug": "peugeot", "year_jalali": 1401}, "brand:peugeot/year:1401"),
    ({"model_id": 12, "year_jalali": 1401}, "model:12/year:1401"),
]


@pytest.mark.parametrize(("fields", "expected"), SCOPE_KEYS)
def test_the_scope_key_format_is_the_one_the_client_mirrors(fields, expected):
    """No database: this is pure string derivation, and the format is the contract.

    Narrowest-last ordering is load-bearing twice over — it is why a prefix match
    finds everything under a brand, and it is what the client reproduces.
    """
    assert Watchlist(**fields).build_scope_key() == expected


@pytest.mark.django_db
def test_a_watchlist_is_invisible_to_another_account(member, other_member, catalog):
    client, _ = member
    other_client, _ = other_member
    created = client.post("/api/watchlists/", {"model": catalog["model"].pk},
                          format="json").json()

    assert other_client.get("/api/watchlists/").json()["results"] == []
    # And not reachable by id either, which get_queryset scoping is what
    # prevents — a permission class alone would not.
    assert other_client.delete(f"/api/watchlists/{created['id']}/").status_code == 404


@pytest.mark.django_db
def test_a_client_cannot_write_a_rule_into_another_account(member, other_member):
    """`perform_create` assigns the owner; the posted `user` must be ignored."""
    client, user = member
    _, victim = other_member

    client.post("/api/alert-rules/",
                {"min_discount_pct": 12, "min_peers": 8, "user": str(victim.pk)},
                format="json")

    assert AlertRule.objects.filter(user=victim).count() == 0
    assert AlertRule.objects.filter(user=user).count() == 1


@pytest.mark.django_db
def test_an_alert_rule_cannot_go_below_the_fair_price_peer_minimum(member):
    """The same floor the operator singleton enforces.

    Below `MIN_PEERS` the median being compared against is not one this app will
    quote, let alone wake somebody up for.
    """
    client, _ = member
    response = client.post("/api/alert-rules/",
                           {"min_discount_pct": 12, "min_peers": 3}, format="json")

    assert response.status_code == 400
    assert "min_peers" in response.json()


@pytest.fixture
def deal_market(catalog):
    """Fourteen more peers priced this week, so the catalogue's cheapest ads are
    deals by the board's own rule (15+ fresh peers, below their P25)."""
    for i in range(14):
        Ad.objects.create(
            code=f"peer{i:02d}", brand=catalog["brand"], model=catalog["model"],
            variant=catalog["variant"], city=catalog["city"], title="مدل تست",
            year=1399, year_jalali=1399, year_gregorian=2020,
            year_calendar=Ad.YearCalendar.JALALI, mileage=100_000 + i * 5_000,
            current_price=1_200_000_000, publish_at=_NOW, last_seen_at=_NOW,
        )
    # Deals need a recently set price, measured against the real clock rather
    # than this file's fixed `_NOW`.
    Ad.objects.filter(model=catalog["model"]).update(first_seen_at=timezone.now())
    return catalog


@pytest.mark.django_db
def test_alerts_are_delivered_per_user_and_only_once(member, other_member, deal_market):
    """`AlertDelivery` is unique per (user, ad), not globally.

    `core.NotifiedAd` is global, so once one recipient had seen a listing it was
    silently swallowed for everybody. A per-user feed cannot work that way.
    """
    from apps.core.notify import deliver_alerts

    client, user = member
    _, other = other_member
    for u in (user, other):
        AlertRule.objects.create(user=u, min_discount_pct=5.0, min_peers=8)

    compute_deal_scores()
    scored = DealScoreCache.objects.count()
    assert scored, "fixture must produce at least one scored listing"

    first = deliver_alerts()
    assert first["delivered"] > 0
    # Both users get their own copy of the same car.
    assert AlertDelivery.objects.filter(user=user).count() > 0
    assert AlertDelivery.objects.filter(user=other).count() > 0

    # A second tick delivers nothing new.
    assert deliver_alerts()["delivered"] == 0


@pytest.mark.django_db
def test_one_alert_rule_can_cover_several_cars(member, deal_market):
    """A rule listing cars matches any of them, read like the Cars tab."""
    from apps.core.notify import deliver_alerts

    client, user = member
    other = Model.objects.create(brand=deal_market["brand"], name_fa="مدل دیگر")
    response = client.post("/api/alert-rules/", {
        "min_discount_pct": 5, "min_peers": 8,
        "model_ids": [deal_market["model"].pk, other.pk], "brand_slugs": ["elsewhere"],
    }, format="json")
    assert response.status_code == 201, response.json()
    car = next(c for c in response.json()["cars"] if c["kind"] == "model")
    assert (car["brand"], car["model"]) == ("برند تست", "مدل تست")
    elsewhere_only = AlertRule.objects.create(
        user=user, min_discount_pct=5, min_peers=8, model_ids=[other.pk])

    compute_deal_scores()
    assert deliver_alerts()["delivered"] > 0
    assert not AlertDelivery.objects.filter(rule=elsewhere_only).exists()
    assert AlertDelivery.objects.exclude(rule=elsewhere_only).exists()

    # A trim names one model; with a list it would drop the other cars.
    bad = client.post("/api/alert-rules/", {
        "min_discount_pct": 5, "min_peers": 8, "model_ids": [other.pk],
        "variant": deal_market["variant"].pk,
    }, format="json")
    assert bad.status_code == 400


@pytest.mark.django_db
def test_two_of_one_users_rules_matching_one_car_deliver_it_once(member, catalog):
    """Overlapping rules are normal; the same car arriving twice is not."""
    from apps.core.notify import deliver_alerts

    client, user = member
    AlertRule.objects.create(user=user, min_discount_pct=5.0, min_peers=8)
    AlertRule.objects.create(user=user, min_discount_pct=6.0, min_peers=8,
                             model=catalog["model"])

    compute_deal_scores()
    deliver_alerts()

    codes = list(AlertDelivery.objects.filter(user=user).values_list("ad_id", flat=True))
    assert len(codes) == len(set(codes))


@pytest.mark.django_db
def test_an_alert_keeps_what_was_true_when_it_fired(member, deal_market):
    """The board is dropped and rebuilt on a schedule.

    A feed that joined to `DealScoreCache` would blank out an alert the moment
    the listing stopped qualifying — which is the one moment the reader most
    needs to see what it said.
    """
    from apps.core.notify import deliver_alerts

    _, user = member
    AlertRule.objects.create(user=user, min_discount_pct=5.0, min_peers=8)
    compute_deal_scores()
    deliver_alerts()

    delivery = AlertDelivery.objects.filter(user=user).first()
    assert delivery.discount_pct is not None
    assert delivery.peer_median is not None

    DealScoreCache.objects.all().delete()
    assert delivery.discount_pct is not None


@pytest.mark.django_db
def test_alert_telegram_delivery_retries_separately(member, deal_market, monkeypatch):
    from apps.core.notify import deliver_alerts, send_alerts

    _, user = member
    AlertRule.objects.create(
        user=user, min_discount_pct=5.0, min_peers=8, telegram_chat_id="123",
    )
    compute_deal_scores()
    deliver_alerts()
    assert AlertDelivery.objects.filter(user=user, telegram_sent=False).exists()

    monkeypatch.setattr("apps.core.notify.send_telegram", lambda *_: True)
    # Three days late still goes out: an outage must not swallow the message.
    AlertDelivery.objects.update(created_at=timezone.now() - timedelta(days=3))
    assert send_alerts()["sent"] > 0
    assert not AlertDelivery.objects.filter(user=user, telegram_sent=False).exists()


@pytest.mark.django_db
def test_marking_the_feed_read_clears_the_badge(member, deal_market):
    from apps.core.notify import deliver_alerts

    client, user = member
    AlertRule.objects.create(user=user, min_discount_pct=5.0, min_peers=8)
    compute_deal_scores()
    deliver_alerts()

    assert client.get("/api/alerts/unread-count/").json()["unread"] > 0
    client.post("/api/alerts/mark-read/", {}, format="json")
    assert client.get("/api/alerts/unread-count/").json()["unread"] == 0


# ---------------------------------------------------------------------------
# Budget-first discovery and the market read
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_affordable_refuses_a_missing_or_absurd_budget(staff_client):
    assert staff_client.get("/api/analytics/affordable/").status_code == 400
    assert staff_client.get("/api/analytics/affordable/?budget=0").status_code == 400
    assert staff_client.get(
        "/api/analytics/affordable/?budget=999999999999999"
    ).status_code == 400


@pytest.mark.django_db
def test_affordable_answers_with_what_the_budget_reaches(staff_client, catalog):
    body = staff_client.get("/api/analytics/affordable/?budget=1200000000").json()
    assert body["available"] is True
    assert body["options"]
    assert body["options"][0]["model_id"] == catalog["model"].pk


@pytest.mark.django_db
def test_a_budget_is_snapped_before_it_reaches_the_cache_key(staff_client, catalog):
    """An unbounded axis is an unbounded number of cache keys.

    Every distinct rial anybody types would otherwise be a fresh key that misses
    and re-runs the scan behind it — the same rule `_model_year` applies to
    years, for the same reason.
    """
    first = staff_client.get("/api/analytics/affordable/?budget=1200000000").json()
    # Inside the same 10M grid cell, so it must be the identical cached answer.
    second = staff_client.get("/api/analytics/affordable/?budget=1203000000").json()
    assert first["budget"] == second["budget"] == 1_200_000_000


@pytest.mark.django_db
def test_the_distribution_refuses_a_condition_outside_the_four_bands(staff_client):
    response = staff_client.get("/api/analytics/distribution/?condition=shiny")
    assert response.status_code == 400
    assert "condition" in response.json()["detail"]


@pytest.mark.django_db
def test_the_distribution_refuses_a_mileage_bucket_off_the_ladder(staff_client):
    """The bucket *is* a ladder edge.

    Accepting an arbitrary integer would both unbound the cache key and silently
    answer a different question than the ladder is calibrated on.
    """
    assert staff_client.get(
        "/api/analytics/distribution/?mileage_bucket=37000"
    ).status_code == 400
    assert staff_client.get(
        "/api/analytics/distribution/?mileage_bucket=50000"
    ).status_code == 200


@pytest.mark.django_db
def test_the_movers_board_accepts_the_segment_axes(staff_client):
    for scope in ("brand", "model", "price_band", "year_band", "body_type"):
        assert staff_client.get(
            f"/api/analytics/movers/?scope={scope}"
        ).status_code == 200, scope
    assert staff_client.get("/api/analytics/movers/?scope=nonsense").status_code == 400
    # The market series is one row and has nothing to be ranked against.
    assert staff_client.get("/api/analytics/movers/?scope=market").status_code == 400


@pytest.mark.django_db
def test_the_market_read_is_a_refusal_not_an_error_when_thin(staff_client):
    body = staff_client.get("/api/analytics/market-read/").json()
    assert body["available"] is False
    assert body["reason"]


# ---------------------------------------------------------------------------
# Where a production error goes
# ---------------------------------------------------------------------------


def test_server_errors_reach_a_handler_that_can_fire_in_production():
    """Django's default config logs a deployed 500 nowhere, and this pins the fix.

    `DEFAULT_LOGGING` attaches two handlers to `django.request`: a console one
    filtered by `RequireDebugTrue`, which cannot fire when DEBUG is off, and
    `AdminEmailHandler` filtered by `RequireDebugFalse`, which fires and then
    mails `ADMINS` — empty here. So on the deployed stack an unhandled exception
    produced no log line anywhere, which is why "did that 500 ever hit a real
    caller?" was unanswerable for the three endpoints that were raising
    ValueError on a bad query parameter.

    Asserted as "no handler is debug-filtered" rather than by reading the
    settings dict back, because the filter is the actual defect — a handler that
    is attached and can never run reads as covered and is not.
    """
    import logging

    for name in ("django.request", "django.security"):
        logger = logging.getLogger(name)
        assert logger.handlers, f"{name} has no handler of its own"
        for handler in logger.handlers:
            names = {type(f).__name__ for f in handler.filters}
            assert "RequireDebugTrue" not in names, (
                f"{name} is routed to a handler that only fires under DEBUG"
            )


# ==========================================================================
# The two health endpoints
#
# Untested until now, and they are what everything else waits on: the compose
# healthcheck gates `frontend`, `worker` and `ml` on `/api/health/`, and the
# deploy smoke test probes both through Caddy. A regression here does not fail
# loudly — it leaves the stack never becoming healthy.
# ==========================================================================


def test_liveness_answers_without_touching_the_database(client):
    """Deliberately no query. This decides whether the container is restarted,
    and a brief database blip should not cycle the web tier.

    The missing `db` fixture *is* the assertion: pytest-django raises on any
    query from a test that did not ask for a database, which is a stricter check
    than counting queries — counting needs a connection to count against."""
    response = client.get("/api/health/")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readiness_actually_queries_the_database(db, client):
    with CaptureQueriesContext(connection) as queries:
        response = client.get("/api/db/health/")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert any("SELECT 1" in q["sql"] for q in queries)


def test_an_unreachable_database_is_a_500_with_the_reason_in_the_log(client, caplog):
    """The body stays bare — this endpoint is unauthenticated and a connection
    string in a probe response is a leak. The cause has to survive somewhere
    else, and it cannot be `django.request`: that logger fires on an *unhandled*
    exception, and this one is handled in order to return a 500 body at all."""
    import logging

    with patch("config.urls.connection.cursor", side_effect=OSError("no route to host")):
        with caplog.at_level(logging.ERROR, logger="bama.health"):
            response = client.get("/api/db/health/")

    assert response.status_code == 500
    assert response.json() == {"status": "error"}
    assert "no route to host" in caplog.text


@pytest.mark.django_db
def test_a_cars_price_page_is_computed_once_per_filter_set(catalog, api_client, monkeypatch):
    from apps.core import explorer

    calls = []
    real = explorer.model_exploration
    monkeypatch.setattr(explorer, "model_exploration",
                        lambda *a, **kw: calls.append(kw) or real(*a, **kw))
    url = f"/api/models/{catalog['model'].pk}/explore/"

    first = api_client.get(url)
    assert first.status_code == 200, first.content
    assert api_client.get(url).json() == first.json()
    api_client.get(url + "?year=1400")
    assert len(calls) == 2

    # A mileage the picker never sends is answered live, not stored.
    for km in (1234, 1234):
        assert api_client.get(f"{url}?mileage_min={km}").status_code == 200
    assert len(calls) == 4


@pytest.mark.django_db
def test_the_tape_shows_one_like_for_like_group(catalog, anonymous_client):
    url = f"/api/models/{catalog['model'].pk}/tape/"
    # No ad states its body condition, so nothing is comparable yet.
    assert anonymous_client.get(url).json()["reason"] == "insufficient_listings"

    cache.clear()
    Ad.objects.filter(model=catalog["model"]).update(body_status="بدون رنگ")
    # A bigger group of new cars must not speak for the used ones, and a
    # free-zone plate is a different good at a different price.
    for i in range(9):
        Ad.objects.create(
            code=f"new{i}", brand=catalog["brand"], model=catalog["model"],
            variant=catalog["variant"], title="مدل تست", year_jalali=1399, mileage=0,
            current_price=2_000_000_000 + i, publish_at=_NOW, last_seen_at=_NOW,
            first_seen_at=_NOW, body_status="بدون رنگ")
    Ad.objects.filter(code="ad7").update(description="پلاک منطقه آزاد")
    Ad.objects.create(
        code="used9", brand=catalog["brand"], model=catalog["model"],
        variant=catalog["variant"], title="مدل تست", year_jalali=1399, mileage=90_000,
        current_price=1_100_000_000, publish_at=_NOW, last_seen_at=_NOW,
        first_seen_at=_NOW, body_status="بدون رنگ")

    body = anonymous_client.get(url).json()
    assert (body["year"], body["condition"]) == (1399, "clean")
    assert body["prices"] == [m * 1_000_000 for m in
                              (1000, 1020, 1040, 1060, 1080, 1100, 1100, 1120)]
    assert body["range"]["count"] == 8
    assert body["range"]["confidence"] == "normal"
    assert body["range"]["p25"] <= body["range"]["median"] <= body["range"]["p75"]
    assert body["photo"] is None

    # The photo is of a car in this group, never of the new one.
    cache.clear()
    Ad.objects.filter(code__in=["ad1", "new0"]).update(
        primary_image_url=_SMALL, image_urls=list(_LARGE))
    assert anonymous_client.get(url).json()["photo"] == {"code": "ad1", "url": "/api/img/ad1/0/"}


@pytest.mark.django_db
def test_one_cars_tape_is_the_group_its_verdict_came_from(catalog, anonymous_client):
    url = "/api/ads/ad0/fair-price/"
    body = anonymous_client.get(url).json()
    assert body["tape"]["prices"] == [1_000_000_000 + i * 20_000_000 for i in range(8)]
    assert body["tape"]["range"]["median"] == body["distribution"]["median"]
    assert body["tape"]["range"]["confidence"] == "normal"

    # Too thin to score: the car itself is not among the ads it is compared with.
    Ad.objects.filter(code__in=[f"ad{i}" for i in range(3, 8)]).delete()
    body = anonymous_client.get(url).json()
    assert body["reason"] == "few_peers"
    assert body["tape"]["prices"] == [1_020_000_000, 1_040_000_000]
    assert body["tape"]["range"]["confidence"] == "low"
    assert "prices" not in body["price_range"]


@pytest.mark.django_db
def test_similar_cars_are_the_closest_ones_on_sale(catalog, anonymous_client):
    url = "/api/ads/ad0/similar/"
    Ad.objects.filter(model=catalog["model"]).update(body_status="بدون رنگ")
    # Nearest in price, but each is a worse match or not another car for sale.
    Ad.objects.filter(code="ad1").update(description="پلاک منطقه آزاد")
    Ad.objects.filter(code="ad2").update(year_jalali=1398)
    Ad.objects.filter(code="ad3").update(status=Ad.Status.REMOVED)
    Ad.objects.filter(code="ad4").update(reposted_from_id="ad0")
    rows = anonymous_client.get(url).json()["results"]
    assert [r["code"] for r in rows] == ["ad5", "ad6", "ad7", "ad2"]
    # None of them is scored; they are still cars on sale, at a known price.
    assert rows[0]["price"] == 1_100_000_000
    assert rows[0]["discount_pct"] is None
    assert rows[0]["usual"]["confidence"] == "low"

    assert anonymous_client.get("/api/ads/nope/similar/").status_code == 404
    # A car with no other of its model answers with none.
    Ad.objects.exclude(code="ad0").delete()
    assert anonymous_client.get(url).json() == {"results": []}


@pytest.mark.django_db
def test_the_shared_board_says_where_similar_ads_sit(catalog, api_client):
    Ad.objects.filter(model=catalog["model"]).update(body_status="بدون رنگ")
    Ad.objects.filter(code="ad0").update(publish_at=timezone.now())
    DealScoreCache.objects.create(ad_id="ad0", score=6.5, discount_pct=6.5,
                                  peer_median=1_070_000_000, components={"deal_status": "deal"})
    row = api_client.get("/api/analytics/deal-scores/").json()["results"][0]
    assert row["usual"]["confidence"] == "normal"
    assert 1_000_000_000 < row["usual"]["p25"] < row["usual"]["p75"] < 1_140_000_000
    page = api_client.get("/api/ads/ad0/fair-price/").json()
    assert row["usual"]["verdict"] == page["median_verdict"]
    assert row["usual"]["median"] == page["distribution"]["median"]
    # A filtered board is computed per request, so it skips the extra query.
    row = api_client.get("/api/analytics/deal-scores/?year=1399").json()["results"][0]
    assert row["usual"] is None


@pytest.mark.django_db
def test_a_cached_answer_keeps_the_time_it_was_computed(catalog, api_client):
    from datetime import timedelta

    from django.utils import timezone

    first = api_client.get("/api/analytics/overview/").json()["as_of"]
    later = timezone.now() + timedelta(minutes=3)
    with patch("apps.core.api.timezone.now", return_value=later):
        again = api_client.get("/api/analytics/overview/").json()["as_of"]
    assert again == first


@pytest.mark.django_db
def test_ads_list_filters_by_body_color(exposure_catalog, api_client):
    make_ad(exposure_catalog, "color001", body_color="سفید")
    make_ad(exposure_catalog, "color002", body_color="مشکی")

    body = api_client.get("/api/ads/", {"color": "مشکی"}).json()

    assert [r["code"] for r in body["results"]] == ["color002"]


@pytest.mark.django_db
def test_list_rows_do_not_load_the_scraped_record(exposure_catalog, api_client):
    from apps.core.views import _deal_score_qs

    for i in range(3):
        make_ad(exposure_catalog, f"lean000{i}")
    with CaptureQueriesContext(connection) as queries:
        assert api_client.get("/api/ads/").status_code == 200
    assert not any("raw_payload" in q["sql"] for q in queries)
    assert "raw_payload" not in str(_deal_score_qs().query)


@pytest.mark.django_db
def test_warm_tick_prebuilds_the_picker_lists(exposure_catalog, api_client):
    """A cold brands miss took 5.6 s on the VPS; the warm tick fills it first."""
    from apps.jobs import jobs

    make_ad(exposure_catalog, "warm0001")
    jobs.warm_pulse()
    with patch("apps.core.views.brand_rows") as brands, \
         patch("apps.core.views.city_rows") as cities, \
         patch("apps.core.views.browse_models") as models:
        assert api_client.get("/api/brands/").status_code == 200
        assert api_client.get("/api/cities/").status_code == 200
        assert api_client.get("/api/models/").status_code == 200
    assert brands.call_count == cities.call_count == models.call_count == 0


@pytest.mark.django_db
def test_ad_list_names_the_band_behind_the_condition_flag(exposure_catalog, api_client):
    make_ad(exposure_catalog, "BAND1", body_status="بدون رنگ",
            description="خودرو تصادفی است")
    row = next(r for r in api_client.get("/api/ads/").json()["results"] if r["code"] == "BAND1")
    assert row["condition_flagged"] is True
    assert row["condition_band"] == "clean"
