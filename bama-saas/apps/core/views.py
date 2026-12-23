"""The read API: catalog, markets, the deal board, the index, research.

Every view names its own permission. Cars, one car, prices and trends are open
to signed-out visitors; an answer no public page asks for stays signed-in. The
whole list is pinned in ``tests/test_public_access.py``.

Every research answer ships inside ``envelope`` — as_of, coverage, methodology
version. That is not decoration: these numbers come from a crawl that can be
incomplete, and a survival curve computed across a coverage hole reads crawler
downtime as cars leaving the market.

Medians, never means. Asking prices here are heavily right-skewed and a handful
of typo listings (a Peugeot 206 at 5.8 trillion toman) dragged the mean to
roughly twice the median, so the headline number described no car on the market.
They are computed in Python: there is no portable ORM median aggregate.
"""

from __future__ import annotations

import hashlib
import statistics
from collections import defaultdict
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.db.models import Case, Count, F, IntegerField, Q, Value, When
from django.http import FileResponse, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.generics import ListAPIView
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated
from rest_framework.response import Response

from apps.common.contacts import hide_contacts
from apps.common.parsing import normalize_model_year
from apps.common.verify import MAX_JALALI_YEAR, MIN_JALALI_YEAR
from apps.core import explorer, images, pricing, pulse, research
from apps.core.api import (
    cache_key,
    cached,
    cached_answer,
    envelope,
)
from apps.core.filters import AdFilter, car_scope_q
from apps.core.limits import (
    SEARCH_THROTTLES,
    TOO_DEEP,
    AdPagination,
    PageTooDeep,
    check_depth,
)
from apps.core.models import (
    Ad,
    AdVersionPhoto,
    Brand,
    City,
    DealScoreCache,
    MarketIndex,
    Model,
    NotifierSettings,
    PriceObservation,
    Variant,
)
from apps.core.quality import (
    CONDITION_BANDS,
    PEER_BANDS,
    condition_band,
    condition_discounted,
    verified,
    verified_by_ad,
    without_high_outliers,
)
from apps.core.serializers import (
    AdListSerializer,
    AdSerializer,
    BrandSerializer,
    NotifierSettingsSerializer,
    VariantSerializer,
)
from apps.ml.models import AdPrediction

# Shorter than the worker tick, so a cached landing page is never more than one
# cycle behind the data it summarises.
MARKETS_CACHE_SECONDS = 300
# Picker counts (brands, cities, the default model list) scan every listable ad
# — 1-5 s each on the VPS, and the model browser fires three at once. The warm
# tick (every 30 min) rewrites them, so this outlives it and no reader ever
# pays for a miss; the crawl moves these by a handful per tick.
CATALOG_CACHE_SECONDS = 45 * 60
# Shorter than the hot tick that rebuilds the board.
DEAL_BOARD_CACHE_SECONDS = 300
# A car's price page reads every listing of that car in Python: ~1 s of CPU for
# a 206 on the VPS. Uncached, 20 readers queued it to 12.6 s at the median
# (load test 2026-10-15). Shared by every reader, so held like the catalog.
EXPLORE_CACHE_SECONDS = 600
# The (min, max) pairs the price page's mileage picker sends: `MILEAGE_PRESETS`
# in ui/web/src/components/FilterPanel.tsx, plus no mileage filter at all.
EXPLORE_MILEAGE_BANDS = frozenset({
    (None, None), (0, 0), (1, 5_000), (1, 10_000), (1, 20_000), (1, 50_000),
    (1, 100_000), (100_001, None),
})
# Five counts over every listable ad plus coverage; it moves a few ads a tick.
OVERVIEW_CACHE_SECONDS = 1800




# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------


class BrandViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [AllowAny]
    # Pickers list only catalog rows some ad uses: an empty row is a leftover
    # of an old identity rule, and showing it offers a car nobody can find.
    queryset = Brand.objects.filter(ads__isnull=False).distinct()
    serializer_class = BrandSerializer
    lookup_field = "slug"
    pagination_class = None

    def get_queryset(self):
        listable = without_high_outliers(pricing.scorable_rows())
        return self.queryset.annotate(
            ad_count=Count("ads", filter=Q(ads__in=listable), distinct=True),
        ).order_by("-ad_count", "name_fa")

    def list(self, request, *args, **kwargs):
        return Response(cached("catalog:brands", CATALOG_CACHE_SECONDS, brand_rows))


def brand_rows() -> list:
    return BrandSerializer(BrandViewSet().get_queryset(), many=True).data


@api_view(["GET"])
@permission_classes([AllowAny])
def cities(request):
    """City choices counted over the same visible listings as the Explorer."""
    return Response(cached("catalog:cities", CATALOG_CACHE_SECONDS, city_rows))


def city_rows() -> list[dict]:
    listable = without_high_outliers(pricing.scorable_rows())
    rows = City.objects.annotate(
        ad_count=Count("ads", filter=Q(ads__in=listable), distinct=True),
    ).filter(ad_count__gt=0).order_by("-ad_count", "name_fa", "pk")
    return [{"id": c.pk, "name_fa": c.name_fa, "province": c.province,
             "ad_count": c.ad_count} for c in rows]


class ModelVariantsView(ListAPIView):
    permission_classes = [AllowAny]
    serializer_class = VariantSerializer
    pagination_class = None

    def get_queryset(self):
        model = get_object_or_404(Model, pk=self.kwargs["model_pk"])
        return (Variant.objects.filter(model=model, ads__isnull=False).distinct()
                .order_by("name_fa"))


# How many models a search returns. The catalog has a long tail of one-listing
# models; a picker that lists all of them is a scroll, not a choice.
MODEL_SEARCH_LIMIT = 60


@api_view(["GET"])
@permission_classes([AllowAny])
def model_search(request):
    """Models across every brand, searchable, with how many listings each has.

    The filter panel used to force brand-then-model: to find a 206 you first had
    to know it is a پژو and pick that. This is the flat list behind a single
    "which car" box, so typing the model name is enough.

    Counted over the same population the Explorer lists, or the number beside a
    model would promise listings the next screen does not show.

    ``?id=`` resolves one model by primary key, ignoring the search and brand
    filters. A screen restored from a shared URL knows the id and nothing else,
    and the ranked list only reaches 60 rows — so without this the picker on a
    link to an unpopular model could not name the car the page was about.
    """
    params = request.query_params
    qs = Model.objects.select_related("brand")
    by_id = (params.get("id") or "").strip()
    if by_id:
        # A comma list too: the Cars tab names every car it is filtering on.
        ids = [i for i in by_id.split(",")[:10] if i.strip()]
        qs = qs.filter(pk__in=ids) if all(i.isdigit() for i in ids) else qs.none()
    else:
        if brand := params.get("brand"):
            qs = qs.filter(brand__slug=brand)
        if q := (params.get("q") or "").strip():
            from apps.core.normalization import (
                ASSEMBLER_BRAND_SLUGS,
                normalize_text,
                search_tokens,
                to_persian_digits,
                token_variants,
            )

            tokens = search_tokens(q)
            if tokens:
                for t in tokens:
                    token_q = Q(brand__slug__icontains=t)
                    for variant in token_variants(t):
                        token_q |= (Q(name_fa__icontains=variant)
                                    | Q(brand__name_fa__icontains=variant))
                    persian_t = to_persian_digits(t)
                    if persian_t != t:
                        token_q |= Q(name_fa__icontains=persian_t)

                    # Check assembler aliases
                    norm_t = normalize_text(t)
                    if norm_t in ASSEMBLER_BRAND_SLUGS:
                        token_q |= Q(brand__slug__in=ASSEMBLER_BRAND_SLUGS[norm_t])

                    qs = qs.filter(token_q)

    if by_id:
        return Response(_model_rows(qs, by_id=True))
    # Typed text too: «تارا» took 3.4 s uncached. The input is debounced, so a
    # key per settled query is a handful per search, and LRU evicts the rest.
    if q := (params.get("q") or "").strip():
        key = cache_key("catalog:models:q", {"q": q[:60], "brand": params.get("brand") or ""})
        return Response(cached(key, CATALOG_CACHE_SECONDS, lambda: _model_rows(qs)))
    brand = params.get("brand") or ""
    return Response(cached(models_cache_key(brand), CATALOG_CACHE_SECONDS,
                           lambda: browse_models(brand)))


def _model_rows(qs, *, by_id: bool = False) -> list[dict]:
    listable = without_high_outliers(pricing.scorable_rows())
    rows = qs.annotate(ad_count=Count("ads", filter=Q(ads__in=listable), distinct=True))
    if not by_id:
        # A model nobody is currently selling is noise in a picker — but it is
        # still the answer when the caller asked for that exact model by id, and
        # a screen that cannot name the car it is about is worse than one
        # reporting an empty count.
        rows = rows.filter(ad_count__gt=0)
    rows = rows.order_by("-ad_count", "name_fa")[:MODEL_SEARCH_LIMIT]
    return [{"id": m.id, "name_fa": m.name_fa, "brand_slug": m.brand_id,
             "brand_name": m.brand.name_fa, "ad_count": m.ad_count}
            for m in rows]


def models_cache_key(brand: str = "") -> str:
    return cache_key("catalog:models", {"brand": brand})


def browse_models(brand: str = "") -> list[dict]:
    """The picker's default list: no typed text, optionally one brand."""
    qs = Model.objects.select_related("brand")
    return _model_rows(qs.filter(brand__slug=brand) if brand else qs)


@api_view(["GET"])
@permission_classes([AllowAny])
def model_explore(request, model_pk: int):
    """Direct asking evidence; a rare group never becomes a made-up estimate."""
    get_object_or_404(Model, pk=model_pk)
    allowed = {"variant", "year", "city", "condition", "mileage_min", "mileage_max"}
    unknown = sorted(set(request.query_params) - allowed)
    if unknown:
        return Response({"detail": f"unknown query parameter(s): {', '.join(unknown)}"},
                        status=status.HTTP_400_BAD_REQUEST)
    try:
        numeric = {}
        numeric["year"] = _year(request.query_params, "year")
        for key in ("variant", "city", "mileage_min", "mileage_max"):
            raw = request.query_params.get(key)
            numeric[key] = int(raw) if raw else None
            if numeric[key] is not None and numeric[key] < 0:
                raise ValueError(f"{key} must be nonnegative")
        if (numeric["mileage_min"] is not None and numeric["mileage_max"] is not None
                and numeric["mileage_min"] > numeric["mileage_max"]):
            raise ValueError("mileage_min must not exceed mileage_max")
        condition = request.query_params.get("condition") or None
        if condition and condition not in PEER_BANDS:
            raise ValueError(f"condition must be one of {', '.join(PEER_BANDS)}")
    except ValueError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    def produce():
        return explorer.model_exploration(
            model_pk, variant_id=numeric["variant"], year=numeric["year"],
            city_id=numeric["city"], condition=condition,
            mileage_min=numeric["mileage_min"], mileage_max=numeric["mileage_max"],
        )

    # Only the filter sets the price page can produce are cached; anything else
    # (a hand-typed mileage, an id that is not this car's) is answered live, so
    # a client cannot fill Redis by walking a parameter.
    canonical = (
        (numeric["mileage_min"], numeric["mileage_max"]) in EXPLORE_MILEAGE_BANDS
        and (numeric["variant"] is None
             or Variant.objects.filter(pk=numeric["variant"], model_id=model_pk).exists())
        and (numeric["city"] is None or City.objects.filter(pk=numeric["city"]).exists())
    )
    if not canonical:
        return Response(produce())
    key = cache_key("explore", {"model": model_pk, "condition": condition, **numeric})
    return Response(cached(key, EXPLORE_CACHE_SECONDS, produce))


@api_view(["GET"])
@permission_classes([AllowAny])
def model_tape(request, model_pk: int):
    """The front page's price tape: one comparable group and its asking prices."""
    get_object_or_404(Model, pk=model_pk)
    return Response(cached(cache_key("tape", {"model": model_pk}), EXPLORE_CACHE_SECONDS,
                           lambda: explorer.model_tape(model_pk)))


# Everything `GET /api/ads/` actually reads: the filterset's own names, the two
# DRF backends' parameters, and the one local flag. Derived from `AdFilter`
# rather than restated, so a filter added there is accepted here without a
# second edit — the failure mode of a hand-maintained copy is a working filter
# rejected as unknown.
_AD_QUERY_PARAMS = frozenset(AdFilter.base_filters) | {
    "page", "ordering", "include_outliers",
    # Read by `AdFilter.filter_queryset` as lists, so not declared filters.
    "brand", "model",
}


# Never read by a list row; `raw_payload` alone is the widest column on Ad.
_UNSHOWN_AD_FIELDS = ("raw_payload", "search_text")


class AdViewSet(viewsets.ReadOnlyModelViewSet):
    """GET /api/ads/ and /api/ads/<code>/.

    The list is `pricing.scorable_rows()` with the *high* cohort outliers hidden
    (?include_outliers=true restores them) — the same population the deal board
    scores and every analytic counts. It used to be a private copy of that
    filter that had drifted: it took any price above zero and never excluded
    instalment listings, so sorting by cheapest-first returned eight حواله
    allocations priced at their deposit before it returned a car, and the app
    printed four different "active listings" totals on four screens.

    Only the high side of the outlier flag is hidden: a price far above its
    peers is noise, a price far below them is the underpriced car this product
    exists to find.

    The detail route is deliberately unrestricted — a saved ad that gets
    delisted must still open, and it renders its own inactive notice.
    """

    permission_classes = [AllowAny]
    throttle_classes = SEARCH_THROTTLES
    pagination_class = AdPagination
    serializer_class = AdSerializer
    lookup_field = "code"
    filterset_class = AdFilter
    ordering_fields = ("current_price", "year", "year_jalali", "mileage",
                       "publish_at", "first_seen_at", "last_seen_at", "image_count")
    search_fields = ("title", "brand__name_fa", "model__name_fa")

    def get_serializer_class(self):
        return AdListSerializer if self.action == "list" else AdSerializer

    def get_queryset(self):
        related = ("brand", "model", "variant", "city", "dealer")
        if self.action != "list":
            return verified(Ad.objects).select_related(*related)
        # The scraped record and the search index are never serialized, and the
        # record is the widest column on the table: loading it for every card
        # was most of the list's time.
        qs = pricing.scorable_rows().select_related(*related).defer(*_UNSHOWN_AD_FIELDS)
        if self.request.query_params.get("include_outliers", "").lower() != "true":
            qs = without_high_outliers(qs)
        return qs

    def paginate_queryset(self, queryset):
        page = super().paginate_queryset(queryset)
        ranges = pricing.low_confidence_ranges(page or ())
        for ad in page or ():
            ad.price_range = ranges.get(ad.code)
        return page

    def list(self, request, *args, **kwargs):
        """Refuse a query parameter nothing here reads.

        DRF ignores unknown parameters, so `?search=پژو` returned every one of
        the 22,997 listings with a 200 and no hint that the search had not
        happened — indistinguishable from a search that matched everything. A
        filter that silently does nothing is worse than one that errors.
        """
        unknown = sorted(set(request.query_params) - _AD_QUERY_PARAMS)
        if unknown:
            return Response(
                {"detail": f"unknown query parameter(s): {', '.join(unknown)}"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            return super().list(request, *args, **kwargs)
        except PageTooDeep:
            # An answer, not an error: the page exists, this reader is asked to
            # narrow the list instead. `count` is null because it was not taken.
            return Response({"count": None, "next": None, "previous": None,
                             "results": [], "detail": TOO_DEEP})


# ---------------------------------------------------------------------------
# Listing photos
# ---------------------------------------------------------------------------


def _archived_response(photo):
    """The archived bytes for one verified photo, or None when the file is gone."""
    path = Path(settings.PHOTO_ARCHIVE_ROOT) / photo.asset.relative_path
    if not path.is_file():
        return None
    response = FileResponse(path.open("rb"), content_type=photo.asset.content_type)
    response["Cache-Control"] = "private, max-age=2592000, immutable"
    response["ETag"] = f'"{photo.asset_id}"'
    return response


@api_view(["GET"])
@permission_classes([AllowAny])
@throttle_classes([])
def listing_image(request, code: str, index: int | None = None):
    """One listing photo, cached in Redis and served from our own origin.

    ``index`` addresses the gallery; the ``/thumb/`` route omits it and gets the
    narrower card-sized file instead.

    Throttle-exempt on purpose. A card page is 24 photos and the detail gallery
    is up to 12 more, so the global per-user rate would start rejecting images
    part-way down the first scroll — and a rate limiter that fires on a page's
    own assets is indistinguishable from the broken CDN this endpoint exists to
    work around. The cost is bounded elsewhere: a response is only ever produced
    for a URL already stored on an ad, and every byte after the first fetch
    comes from cache.

    A cold cache during a Bama block redirects to the CDN rather than 404ing —
    the block is on *our* egress, and the user's own browser can usually still
    reach the picture.
    """
    ad = get_object_or_404(Ad.objects.only("code", "image_urls", "primary_image_url",
                                           "admission_state", "current_version_id"),
                           code=code)
    if settings.ARCHIVE_ADMISSION_REQUIRED:
        photos = (AdVersionPhoto.objects.select_related("asset")
                  .filter(version_id=ad.current_version_id,
                          state=AdVersionPhoto.State.VERIFIED))
        photo = (photos.filter(position=index).first() if index is not None else
                 photos.order_by("position").first())
        if not photo or not photo.asset_id or ad.admission_state != Ad.Admission.READY:
            return Response({"detail": "archived image unavailable"},
                            status=status.HTTP_404_NOT_FOUND)
        response = _archived_response(photo)
        return response or Response({"detail": "archived image missing"},
                                    status=status.HTTP_503_SERVICE_UNAVAILABLE)
    if index is None:
        # Storage policy: the front photo lives on the VPS when archived, so a
        # card keeps its picture after Bama deletes the listing's CDN copy.
        front = (AdVersionPhoto.objects.select_related("asset")
                 .filter(version_id=ad.current_version_id, position=0,
                         state=AdVersionPhoto.State.VERIFIED, asset__isnull=False).first())
        response = front and _archived_response(front)
        if response:
            return response
    url = images.source_url(ad, index)
    if not url:
        return Response({"detail": "no such image"}, status=status.HTTP_404_NOT_FOUND)

    fetched = images.fetch(url)
    if fetched is None:
        return HttpResponseRedirect(url)

    content_type, body = fetched
    response = HttpResponse(body, content_type=content_type)
    # Bama's image URLs are content-addressed, so the bytes behind one of our
    # paths cannot change without the ad's stored URL changing too — which makes
    # this genuinely immutable rather than optimistically so.
    #
    # `private`, not `public`: photos are open to visitors now, but `public`
    # invites any proxy or CDN placed in front to keep its own copies, which
    # would outlive an ad we stop showing. Browsers still cache it.
    response["Cache-Control"] = f"private, max-age={settings.IMAGE_CACHE_SECONDS}, immutable"
    response["Content-Security-Policy"] = "default-src 'none'"
    response["ETag"] = f'"{hashlib.sha256(body).hexdigest()[:32]}"'
    response["Content-Length"] = str(len(body))
    return response


# ---------------------------------------------------------------------------
# Markets and price history
# ---------------------------------------------------------------------------


def _market_summary() -> list[dict]:
    """Every model's price summary, ranked by how many cars are listed.

    Same population as the Explorer and the deal board: it used to omit the
    ACTIVE filter and the instalment exclusion, so its per-model ad counts and
    medians described a set no screen could show.
    """
    rows = (
        pricing.scorable_rows()
        .annotate(
            model_name=F("model__name_fa"),
            brand_slug=F("model__brand__slug"),
            brand_name=F("model__brand__name_fa"),
        )
        .values_list("model_id", "model_name", "brand_slug", "brand_name", "current_price")
    )

    prices: dict = defaultdict(list)
    meta: dict = {}
    for model_id, model_name, brand_slug, brand_name, price in rows.iterator():
        prices[model_id].append(price)
        meta.setdefault(model_id, (model_name, brand_slug, brand_name))

    out = []
    for model_id, values in prices.items():
        model_name, brand_slug, brand_name = meta[model_id]
        out.append({
            "model_id": model_id, "model_name": model_name,
            "brand_slug": brand_slug, "brand_name": brand_name,
            "ad_count": len(values), "min_price": min(values), "max_price": max(values),
            "median_price": int(statistics.median(values)),
        })
    out.sort(key=lambda r: r["ad_count"], reverse=True)
    return out


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def markets(request):
    """Per-model market summary (publish-complete, priced), top-N by ad count."""
    try:
        limit = max(1, min(int(request.query_params.get("limit", 100)), 500))
    except ValueError:
        limit = 100

    # Cached whole and sliced per request, so readers asking for different
    # depths of the same board share one scan rather than one each.
    return Response(cached("markets:summary", MARKETS_CACHE_SECONDS, _market_summary)[:limit])


@api_view(["GET"])
@permission_classes([AllowAny])
def ad_price_history(request, code: str):
    """One ad's change-only price series."""
    ad = get_object_or_404(verified(Ad.objects.all()), code=code)
    rows = (
        verified_by_ad(PriceObservation.objects.filter(ad=ad))
        .order_by("observed_at")
        .values("observed_at", "price", "payment", "prepayment", "installments", "price_type")
    )
    return Response({"code": ad.code, "current_price": ad.current_price,
                     "series": list(rows)})


# ---------------------------------------------------------------------------
# The deal board
# ---------------------------------------------------------------------------

# Confidence label -> its peer-count range, derived from pricing's own tiers
# rather than restated, so retuning a tier cannot leave this filter selecting a
# band the badge no longer means.
_CONFIDENCE_PEERS = {
    label: (threshold, pricing.TIERS[i - 1][0] if i else None)
    for i, (threshold, label) in enumerate(pricing.TIERS)
}


_PG_BIGINT_MAX = 2**63 - 1


def _year(params, key):
    """A model year typed in either calendar, as the stored Jalali year.

    Iranian buyers say "1402" for a Saipa and "2023" for an import; both mean
    the same cohort, and every ad stores both (`normalize_model_year`).
    """
    value = _opt(params, key, int)
    if value is None:
        return None
    jalali = normalize_model_year(value)[0]
    if jalali is None:
        raise ValueError(f"{key} must be a Jalali (1300-1420) or Gregorian "
                         f"(1900-2100) model year")
    return jalali


def _opt(params, key, cast):
    raw = params.get(key)
    if raw in (None, "", "null"):
        return None
    try:
        value = cast(raw)
        # Past bigint every query fails in Postgres with a DataError (a 500).
        if cast is int and not -_PG_BIGINT_MAX <= value <= _PG_BIGINT_MAX:
            raise ValueError(raw)
        return value
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"{key} must be {'an integer' if cast is int else 'a number'}"
        ) from exc


def _condition(params):
    """`?condition=`, refused outside the four bands `quality` defines.

    A closed vocabulary for the same reason `_model_year` is bounded: it enters
    a cache key, and an axis that accepts anything is an axis with unlimited
    distinct keys. It is also the difference between a typo returning an empty
    scope and a typo returning the whole one.
    """
    value = (params.get("condition") or "").strip()
    if not value:
        return None
    if value not in CONDITION_BANDS:
        raise ValueError(f"condition must be one of {', '.join(CONDITION_BANDS)}")
    return value


def _mileage_bucket(params):
    """`?mileage_bucket=`, refused unless it is one of pricing's own edges.

    The bucket *is* the lower edge, so accepting an arbitrary integer would both
    unbound the cache key and silently answer a different question than the one
    the ladder is calibrated on.
    """
    value = _opt(params, "mileage_bucket", int)
    if value is None:
        return None
    if value not in pricing.MILEAGE_BUCKETS:
        raise ValueError(
            "mileage_bucket must be one of "
            f"{', '.join(str(e) for e in pricing.MILEAGE_BUCKETS)}"
        )
    return value


def _model_year(params):
    """`?year=`, refused outside the range the catalogue can hold.

    Every other part of a scope names a row, so the catalogue's own size bounds
    how many distinct scopes exist and therefore how many cache entries. A year
    names nothing, so without this it is any integer at all — and each one is a
    fresh key that misses the cache and re-runs the scan behind it. `verify`
    already refuses to store a year outside these bounds, so nothing in range is
    excluded and this needs no query to decide.
    """
    year = _year(params, "year")
    if year is not None and not (MIN_JALALI_YEAR <= year <= MAX_JALALI_YEAR):
        raise ValueError(f"year must be a Jalali year between "
                         f"{MIN_JALALI_YEAR} and {MAX_JALALI_YEAR}")
    return year


def _deal_score_row(obj, *, now=None):
    components = obj.components or {}
    published = obj.ad.publish_at
    now = now or timezone.now()
    return {
        "code": obj.ad_id,
        # No `score`. The column exists because SQL orders on it, but it is
        # `round(discount_pct, 1)` and nothing more, so shipping it beside
        # `discount_pct` under a name that implies a composite invited the
        # reader to look for weighting that is not there. Freshness band and
        # discount are the whole ordering, and both are already in this row.
        "discount_pct": obj.discount_pct,
        "peer_median": obj.peer_median,
        "peer_count": components.get("peer_count"),
        "confidence": components.get("confidence"),
        # Two different facts, deliberately not merged. `age_days` is how long
        # WE have known about the ad; `days_listed` is how long it has been on
        # Bama by Bama's own reckoning, which is what the ordering uses and what
        # a buyer means by "how long has this been sitting".
        "age_days": components.get("age_days"),
        "days_listed": (now - published).days if published else None,
        "publish_at": published,
        # The band this row was ORDERED by, not one the client re-derives.
        # `days_listed` is a floor to whole days, so recomputing the band from it
        # lands on the wrong side of every edge (an ad aged 3.5 days floors to 3
        # and reads as the 1-3 band while SQL sorted it into 4-7) — which drew a
        # second, out-of-order heading further down the same grid.
        "freshness": getattr(obj, "freshness", None),
        "price": obj.ad.current_price,
        # year_jalali, never Ad.year: the raw column mixes 1399 and 2025.
        "year": obj.ad.year_jalali,
        "mileage": obj.ad.mileage,
        "bama_url": obj.ad.bama_url,
        "title": obj.ad.title,
        "model_name": getattr(obj, "model_name", None),
        "brand_name": getattr(obj, "brand_name", None),
        "image_url": images.ad_image_paths(obj.ad)[0],
        "city_name": obj.ad.city.name_fa if obj.ad.city_id else "",
        "variant_name": obj.ad.variant.name_fa if obj.ad.variant_id else "",
        # Bama's own dealer id, so a shortlist can hold one car per seller.
        "dealer_id": obj.ad.dealer_id,
        # The listing's own explanation for being cheap. Not a reason to hide it,
        # but the cohort key has no condition dimension, so without this the gap
        # looks like free money instead of accident damage.
        "condition_flagged": condition_discounted(
            title=obj.ad.title, description=obj.ad.description,
            body_status=obj.ad.body_status,
        ),
        "body_status": obj.ad.body_status,
        "condition_band": condition_band(obj.ad.body_status),
        "district": getattr(obj.ad, "district", "") or "",
        # How fast this model's listings leave the feed, so "is this a good
        # deal" and "will this car actually move" are answerable on one card.
        # Null when there is not enough clean history — never zero, which would
        # read as "nothing sells".
        "liquidity": components.get("liquidity"),
        # The verdict from `pricing.assess_deals` and what it stood on: `deal`,
        # `check` with its reasons, or null when no fresh, tight peer group
        # exists to judge against.
        "deal_status": components.get("deal_status"),
        "deal_reasons": components.get("deal_reasons") or [],
        "fresh_peers": components.get("fresh_peers"),
        "cheaper_than_pct": components.get("cheaper_than_pct"),
        "price_age_days": components.get("price_age_days"),
        # What the learned models said about this car, or nothing at all. It
        # rides beside the peer median and never replaces it: the discount badge
        # is still measured against `peer_median`, and this is a second,
        # independent account the reader can hold up against it. Absent whenever
        # no model is ACTIVE — a missing estimate must not render as a zero one.
        "ml": _ml_row(obj.ad),
        "components": components,
    }


def _ml_row(ad) -> dict | None:
    """The learned columns for one ad, or ``None`` if it was never scored.

    Deliberately a narrow selection rather than the whole row: the SHAP
    decomposition is six entries per car and the board renders 50 at a time, so
    it is fetched on the detail endpoint where it is actually drawn.
    """
    prediction = getattr(ad, "ml", None)
    if not settings.ML_ENABLED or prediction is None or prediction.price_p50 is None:
        return None
    # Same rule as `inference.prediction_for`; a deal-board row has its score.
    if ad.status != Ad.Status.ACTIVE or not ad.is_verified or ad.price_basis_unclear:
        return None
    return {
        "price_p10": prediction.price_p10,
        "price_p50": prediction.price_p50,
        "price_p90": prediction.price_p90,
        "residual_pct": prediction.residual_pct,
        "anomaly_kind": prediction.anomaly_kind or None,
        "sell_fast_prob": prediction.sell_fast_prob,
        "sell_fast_horizon_days": prediction.sell_fast_horizon_days,
        "value_tier": prediction.value_tier or None,
        "value_tier_rank": prediction.value_tier_rank,
    }


def _freshness_band(now):
    """A 0..4 rank for how recently the ad was published or bumped.

    Computed in SQL so the board can order on it under LIMIT/OFFSET. Nulls sort
    into the last band: an ad with no publish time is not evidence of freshness.
    """
    whens = [
        When(ad__publish_at__gte=now - timedelta(days=days), then=Value(rank))
        for rank, (days, _) in enumerate(pricing.FRESHNESS_BANDS)
    ]
    return Case(*whens, default=Value(len(pricing.FRESHNESS_BANDS)),
                output_field=IntegerField())


def _deal_score_qs(*, now=None, by_freshness: bool = True):
    # Gated on read as well as at build time: the cache is rebuilt periodically,
    # so between an ad going bad and the next rebuild its stale score is still
    # served — and a deal score is the most acted-upon number on the site.
    qs = (
        # `ad__ml` in the same select_related: without it, rendering 50 rows
        # each reaching for its prediction is 50 extra queries — the N+1 this
        # board already pays `ad__city` to avoid.
        verified_by_ad(
            DealScoreCache.objects.select_related("ad", "ad__city", "ad__variant", "ad__ml")
        )
        .annotate(model_name=F("ad__model__name_fa"), brand_name=F("ad__brand__name_fa"))
        .defer(*(f"ad__{f}" for f in _UNSHOWN_AD_FIELDS))
    )
    # Tie-break on ad_id in both orders: hundreds of rows share a score to one
    # decimal, and an unstable sort under LIMIT/OFFSET drops and repeats
    # listings as the reader pages through.
    if not by_freshness:
        return qs.order_by("-score", "ad_id")
    return (
        qs.annotate(freshness=_freshness_band(now or timezone.now()))
        .order_by("freshness", "-score", "ad_id")
    )


BANDS = ("top", "all", "review", "ml")


DEAL_LISTING_FILTERS = ("transmission", "fuel", "color", "body_type", "condition", "q",
                        "seller_type", "listed_from")


@api_view(["GET"])
@permission_classes([AllowAny])
@throttle_classes(SEARCH_THROTTLES)
def deal_scores(request):
    """The board: three bands, freshest first, paginated.

    ``band`` decides which population is being asked for, and the two that are
    ranked put freshness ahead of size of discount. A three-week-old asking
    price is a worse guide to what a car costs today than a fresh one, however
    large the gap looks — the discount still decides order *within* a band.

    * ``top`` (default) — verdict ``deal`` from ``pricing.assess_deals``: price
      set in the last two weeks, below the P25 of 15+ peers priced in the last
      month, typical mileage, nothing in the ad explaining the gap, and within
      three of its group's own spreads. No fixed discount floor or cap.
    * ``all`` — everything at or below the trusted ceiling, same recency
      window, no discount floor.
    * ``review`` — cheaper than its peers for a visible reason: verdict
      ``check`` (stale price, unusual mileage, far outside its group's spread,
      or the ad's own words), a likely mis-filed ad, or past the trusted
      ceiling. Same recency window. Not hidden, but not recommended either.
      Ranked by discount, since that is the thing being reviewed.

    The two ranked bands are therefore disjoint from ``review``: a car whose
    cheapness the listing itself accounts for is not a find.

    Returns ``count`` alongside ``results``: the cache holds ~9,800 rows and the
    screen used to show a hard-coded top 50 with no way forward, which put every
    genuine 5-20% deal out of reach.
    """
    params = request.query_params
    try:
        variant = _opt(params, "variant", int)
        city = _opt(params, "city", int)
        year = _year(params, "year")
        year_min = _year(params, "year_min")
        year_max = _year(params, "year_max")
        price_min = _opt(params, "price_min", int)
        price_max = _opt(params, "price_max", int)
        mileage_min = _opt(params, "mileage_min", int)
        mileage_max = _opt(params, "mileage_max", int)
        limit = max(1, min(_opt(params, "limit", int) or 50, 200))
        offset = max(0, _opt(params, "offset", int) or 0)
    except ValueError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    band = params.get("band") or "top"
    if band == "ml" and not settings.ML_ENABLED:
        return Response({"detail": "The ml band is paused (ML_ENABLED is not 1)."},
                        status=status.HTTP_404_NOT_FOUND)
    if band not in BANDS:
        return Response({"detail": f"band must be one of {', '.join(BANDS)}"},
                        status=status.HTTP_400_BAD_REQUEST)

    try:
        check_depth(request, offset)
    except PageTooDeep:
        return envelope(request, {"count": None, "limit": limit, "offset": offset,
                                  "band": band, "results": [], "detail": TOO_DEEP})

    now = timezone.now()
    window = pricing.deal_window(now=now)
    qs = _deal_score_qs(now=now, by_freshness=band not in ("review", "ml"))
    cutoff = now - timedelta(days=window["window_days"])

    # Every band on this endpoint is a *deal* board, and the cache now holds a
    # valuation for every car including those priced above their peers. Without
    # this the `all` band — which has no threshold of its own — would quietly
    # turn into "every listing" the moment the valuation went universal.
    qs = qs.filter(discount_pct__gt=0)

    # "Cheaper than its peers, and something explains it": a verdict of `check`
    # from `pricing.assess_deals`, a likely mis-filed ad, or a gap past the
    # trusted ceiling. Built as one predicate so the bands cannot drift into
    # overlapping or leaving a row homeless.
    needs_review = (Q(discount_pct__gt=window["ceiling_pct"]) | Q(needs_review=True)
                    | Q(components__deal_status="check"))
    if band == "review":
        qs = qs.filter(needs_review)
    elif band == "ml":
        # The learned board. Two things make it a different question from `top`
        # rather than a re-sort of it: the population is chosen by the model
        # (below its own predicted p10, and *not* a feature-space outlier), and
        # the ordering is the model's residual rather than the cohort discount.
        #
        # The review exclusion still applies. A car whose cheapness the seller
        # already explained is not a find, however far under a prediction it
        # sits — and the model has the condition band as an input, so a
        # structural-damage listing it still calls underpriced is the case most
        # likely to be an attribute nothing in the feature set can see.
        qs = qs.exclude(needs_review).filter(
            ad__ml__anomaly_kind=AdPrediction.Anomaly.UNDERPRICED,
        ).order_by("-ad__ml__residual_pct", "ad_id")
    else:
        qs = qs.exclude(needs_review)
        if band == "top":
            # Not a discount floor: a recently priced car, cheaper than most
            # recently priced peers, with nothing in the ad explaining why.
            qs = qs.filter(components__deal_status="deal")
    qs = qs.filter(ad__publish_at__gte=cutoff)

    filters = {
        "ad__variant_id": variant,
        "ad__city_id": city,
        "ad__year_jalali": year,
        "ad__year_jalali__gte": year_min,
        "ad__year_jalali__lte": year_max,
        "ad__current_price__gte": price_min,
        "ad__current_price__lte": price_max,
        "ad__mileage__gte": mileage_min,
        "ad__mileage__lte": mileage_max,
    }
    qs = qs.filter(**{k: v for k, v in filters.items() if v is not None})
    cars = car_scope_q(params.get("brand"), params.get("model"), prefix="ad__")
    if cars is not None:
        qs = qs.filter(cars)
    # The listing filters the board shares a panel with. Delegated to the
    # listings' own FilterSet so "manual", "contains X" or "painted" mean the
    # same thing on both; the board used to show them as chips and ignore them.
    shared = {k: params[k] for k in DEAL_LISTING_FILTERS if params.get(k)}
    if shared:
        listing = AdFilter(shared, queryset=Ad.objects.all())
        if not listing.is_valid():
            return Response(listing.errors, status=status.HTTP_400_BAD_REQUEST)
        qs = qs.filter(ad__in=listing.qs.values("pk"))

    # peer_count and confidence live in the components JSON. Filtering
    # confidence by its peer-count threshold instead keeps it in SQL.
    confidence = params.get("confidence")
    if confidence in _CONFIDENCE_PEERS:
        lo, hi = _CONFIDENCE_PEERS[confidence]
        qs = qs.filter(components__peer_count__gte=lo)
        if hi is not None:
            qs = qs.filter(components__peer_count__lt=hi)

    # The unfiltered board is the same for every reader and took 4.5 s under
    # load (audit 2026-10-29): it filters JSON fields over every scored car.
    shared_board = set(params) <= {"band", "limit", "offset"}

    def produce():
        page = list(qs[offset:offset + limit])
        # Half a second for a page of cars, so only the cached board carries it.
        usual = explorer.usual_prices([o.ad for o in page]) if shared_board else {}
        return {
            "count": qs.count(), "limit": limit, "offset": offset, "band": band,
            # The thresholds the page is standing on, so the screen can state
            # them rather than describing a filter it does not know the value of.
            "window": window,
            "results": [{**_deal_score_row(o, now=now), "usual": usual.get(o.ad_id)}
                        for o in page],
            "as_of": now,
        }

    if shared_board:
        # Keyed on the window too: a rebuild recomputes it, so a fresh board
        # never waits out the old one's TTL.
        key = cache_key("deals:board", {"band": band, "limit": limit, "offset": offset,
                                        "window": sorted(window.items())})
        payload, cov = cached_answer(key, DEAL_BOARD_CACHE_SECONDS, produce)
        return envelope(request, payload, coverage=cov)
    return envelope(request, produce())


@api_view(["GET"])
@permission_classes([AllowAny])
def deal_score_detail(request, code: str):
    # Same queryset as the board, so the detail card can never disagree with the
    # row the reader clicked.
    return Response(_deal_score_row(get_object_or_404(_deal_score_qs(), ad_id=code)))


@api_view(["GET"])
@permission_classes([AllowAny])
def similar_ads(request, code: str):
    """A few live cars like this one, as the same rows the deal board serves.

    A car whose group is too thin to score has no stored row; it is still a real
    car on sale, so it is listed without a discount.
    """
    ad = get_object_or_404(verified(Ad.objects.defer(*_UNSHOWN_AD_FIELDS)), code=code)
    codes = explorer.similar_codes(ad)
    ads = (Ad.objects.select_related("city", "variant", "ml")
           .defer(*_UNSHOWN_AD_FIELDS).in_bulk(codes))
    scores = {s.ad_id: s for s in DealScoreCache.objects.filter(ad_id__in=codes)}
    usual = explorer.usual_prices(ads.values())
    now = timezone.now()
    rows = []
    for found in (ads[c] for c in codes if c in ads):
        score = scores.get(found.pk) or DealScoreCache(ad=found)
        score.ad = found  # already loaded with its city, trim and estimate
        row = _deal_score_row(score, now=now)
        if not request.user.is_authenticated:
            row["title"] = hide_contacts(row["title"])
        rows.append({**row, "usual": usual.get(found.pk),
                     "age_days": (now - found.first_seen_at).days if found.first_seen_at else None})
    return Response({"results": rows})


def _series_sample(series: list[dict]) -> dict:
    """What the series is standing on, and whether that is enough to say so.

    Every index panel already printed "built from N cohorts and M ads on the
    last day" — but printed it identically whether N was 40 or 2, so a
    year-1386 scope drawn from 2 cohorts and 15 ads got the same presentation as
    the whole market. The judgement belongs with the number, not with whoever
    reads the caption.

    Measured on the most recent day that actually contributed a return: an
    under-covered day carries the level forward with nothing behind it, so its
    zeroes describe the crawler, not the scope.
    """
    contributing = [p for p in series if not p.get("low_coverage")]
    latest = contributing[-1] if contributing else None
    cohorts = (latest or {}).get("cohort_count") or 0
    return {
        "cohort_count": cohorts,
        "ad_count": (latest or {}).get("ad_count") or 0,
        # Same bar the movers leaderboard uses to decide a scope is rankable,
        # and the same one `jobs.market_index` uses to decide a scope gets a
        # series at all — restating it here would be a third copy to retune.
        "thin": cohorts < research.MOVER_MIN_COHORTS,
        "min_cohorts": research.MOVER_MIN_COHORTS,
        # Days inside the window the crawler under-covered, whose returns were
        # withheld. A window with several is a window to read carefully.
        "low_coverage_days": sum(1 for p in series if p.get("low_coverage")),
        # The largest chained step in the window. 1 on a healthy series; the
        # market's biggest single "daily" move sat on a four-day hole.
        "max_gap_days": max((p.get("gap_days") or 1 for p in series), default=1),
    }


def _market_index_payload(scope: str, scope_id: str | None, requested_days: int) -> dict:
    series = research.read_index(scope, scope_id, days=requested_days)
    latest = series[-1] if series else None
    return {
        "scope": scope,
        "scope_id": scope_id,
        "base_value": research.BASE_VALUE,
        "latest_index": latest["index_value"] if latest else None,
        # Total move across the window, which is what a reader wants ("prices
        # are up 3% this month"), not the raw index level.
        "change_pct": (
            round((latest["index_value"] / series[0]["index_value"] - 1) * 100, 2)
            if latest and series[0]["index_value"] else None
        ),
        # The real window, clamped to what exists. A caller asking for 90 days
        # against 29 days of history used to get a short series with nothing
        # saying it was short, and the screen went on calling it "90 days".
        "window": {
            "requested_days": requested_days,
            "days": len(series),
            "clamped": len(series) < requested_days,
            "first_date": series[0]["date"] if series else None,
            "last_date": latest["date"] if latest else None,
        },
        "sample": _series_sample(series),
        "series": series,
    }


@api_view(["GET"])
@permission_classes([AllowAny])
def market_index(request):
    """Composition-controlled price index (base 100).

    Unlike the raw median this cannot move because the mix of listings changed —
    only because prices within a cohort changed.
    """
    params = request.query_params
    scope = params.get("scope", MarketIndex.Scope.MARKET)
    if scope not in MarketIndex.Scope.values:
        return Response({"detail": f"scope must be one of {sorted(MarketIndex.Scope.values)}"},
                        status=status.HTTP_400_BAD_REQUEST)
    scope_id = params.get("id") or None
    if scope != MarketIndex.Scope.MARKET and not scope_id:
        return Response({"detail": f"scope={scope} requires ?id="},
                        status=status.HTTP_400_BAD_REQUEST)
    if scope == MarketIndex.Scope.MARKET:
        scope_id = None  # the market series is keyed on NULL, never a stray ?id
    try:
        requested_days = max(2, min(int(params.get("days", 90)), 3650))
    except (TypeError, ValueError):
        return Response({"detail": "days must be an integer"},
                        status=status.HTTP_400_BAD_REQUEST)

    key = cache_key("market:index", {"scope": scope, "scope_id": scope_id, "days": requested_days})
    payload, coverage = cached_answer(
        key, OVERVIEW_CACHE_SECONDS,
        lambda: _market_index_payload(scope, scope_id, requested_days),
    )
    return envelope(request, payload, coverage=coverage)


# ---------------------------------------------------------------------------
# Research
# ---------------------------------------------------------------------------


def _pulse(answer: pulse.Answer) -> tuple:
    """`cached_answer` arguments for a home-page answer; see `apps.core.pulse`."""
    key, produce = answer
    return key, pulse.PULSE_CACHE_SECONDS, produce


def _window_days(params, default: int = 30) -> int:
    """`?days=`, clamped. Two days is the shortest thing that can have a change."""
    try:
        return max(2, min(int(params.get("days", default)), 3650))
    except (TypeError, ValueError):
        return default


def _leaderboard_limit(params, default: int = 8) -> int:
    """`?limit=`, clamped, never raising.

    These are read-only leaderboards with no meaningful failure mode for a
    junk limit, and `_opt` raises — which turned `?limit=abc` into a 500 rather
    than a board with the default number of rows on it.
    """
    try:
        return max(1, min(int(params.get("limit", default)), 50))
    except (TypeError, ValueError):
        return default


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def movers_view(request):
    """Brands or models ranked by how far their price index moved.

    Ranks the per-scope series the warm tick already writes (see
    jobs.market_index) — the UI asked only ever for the market-wide one, so this
    is reach, not new computation.
    """
    scope = request.query_params.get("scope", MarketIndex.Scope.MODEL)
    if scope not in pulse.RANKABLE_SCOPES:
        return Response({"detail": f"scope must be one of {', '.join(pulse.RANKABLE_SCOPES)}"},
                        status=status.HTTP_400_BAD_REQUEST)
    limit = _leaderboard_limit(request.query_params)
    days = _window_days(request.query_params)
    payload, coverage = cached_answer(*_pulse(pulse.movers(scope, days, limit)))
    return envelope(request, payload, coverage=coverage)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def turnover_view(request):
    """Which models' listings leave the feed fastest, as a completed-window rate.

    Never "sold": the feed carries no reason, so this counts departures.
    """
    limit = _leaderboard_limit(request.query_params)
    days = _window_days(request.query_params)
    payload, coverage = cached_answer(*_pulse(pulse.turnover(days, limit)))
    return envelope(request, payload, coverage=coverage)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def arrivals_view(request):
    """Which models are taking on the most new listings — the supply half."""
    limit = _leaderboard_limit(request.query_params)
    days = _window_days(request.query_params)
    payload, coverage = cached_answer(*_pulse(pulse.arrivals(days, limit)))
    return envelope(request, payload, coverage=coverage)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def distribution_view(request):
    """Asking-price shape for any scope, market-wide down to one model year.

    ``condition`` and ``mileage_bucket`` narrow it to the car the reader
    actually means. Both are bounded to a fixed vocabulary rather than taken as
    given, for the same reason `_model_year` bounds the year: an unbounded axis
    is an unbounded number of cache keys, each one a miss that re-runs the scan
    behind it.

    Cached because the population filter includes the installment-ad regex,
    which the query it lives on documents as an unindexed scan — fine once a
    cycle, not fine once per keystroke in a scope picker.
    """
    params = request.query_params
    try:
        scope = {
            "brand": params.get("brand") or None,
            "model_id": _opt(params, "model", int),
            "variant_id": _opt(params, "variant", int),
            "year_jalali": _model_year(params),
            "condition": _condition(params),
            "mileage_bucket": _mileage_bucket(params),
        }
    except ValueError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    payload, coverage = cached_answer(
        cache_key("distribution", scope), MARKETS_CACHE_SECONDS,
        lambda: research.price_distribution(**scope),
    )
    return envelope(request, payload, coverage=coverage)


@api_view(["GET"])
@permission_classes([AllowAny])
def market_read_view(request):
    """Buy or wait, as one position with the evidence attached.

    The front page had the index, arrivals and turnover as three separate cards
    and left the reader to combine them — which is the one step that actually
    answers "where should I position myself".
    """
    days = _window_days(request.query_params)
    payload, coverage = cached_answer(*_pulse(pulse.market_read(days)))
    return envelope(request, payload, coverage=coverage)


# A budget is user-typed and unbounded, so it is snapped to a coarse grid before
# it reaches the cache key. Without this every distinct rial anybody types is a
# fresh key that misses and re-runs the scan — the same rule `_model_year`
# applies to years, for the same reason. 10M toman is finer than any real
# decision boundary and collapses the keyspace by seven orders of magnitude.
BUDGET_CACHE_GRID = 10_000_000
MAX_BUDGET = 500_000_000_000


def _affordable_limit(params) -> int:
    try:
        return max(1, min(int(params.get("limit", 40)), 400))
    except (TypeError, ValueError):
        return 40


@api_view(["GET"])
@permission_classes([AllowAny])
def affordable_view(request):
    """What a given budget actually buys, grouped by cohort.

    The one endpoint that runs from money to cars rather than from a car to its
    price, which is how most readers arrive.
    """
    params = request.query_params
    try:
        budget = _opt(params, "budget", int)
        if not budget or budget <= 0:
            return Response({"detail": "budget must be a positive integer"},
                            status=status.HTTP_400_BAD_REQUEST)
        if budget > MAX_BUDGET:
            return Response({"detail": f"budget must not exceed {MAX_BUDGET}"},
                            status=status.HTTP_400_BAD_REQUEST)
        tolerance = _opt(params, "tolerance", float)
        mileage_max = _opt(params, "mileage_max", int)
        condition = _condition(params)
    except ValueError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    scope = {
        "budget": budget - (budget % BUDGET_CACHE_GRID),
        "tolerance_pct": (
            research.DEFAULT_TOLERANCE_PCT if tolerance is None else round(tolerance, 1)
        ),
        "brand": params.get("brand") or None,
        "condition": condition,
        "mileage_max": mileage_max,
        # Past the shared leaderboard cap: the screen pages through every car
        # the budget reaches, 40 at a time.
        "limit": _affordable_limit(params),
    }
    key = cache_key("affordable", scope)
    snapped = scope.pop("budget")
    payload, coverage = cached_answer(
        key, MARKETS_CACHE_SECONDS,
        lambda: research.affordable(snapped, **scope),
    )
    return envelope(request, payload, coverage=coverage)


def _movement(model_id: int, variant_id: int | None, year: int | None, days: int) -> dict:
    """The rebased index series for one scope. Pure arithmetic over snapshots."""
    series = research.compute_index(research.cohort_series(
        MarketIndex.Scope.MODEL, str(model_id),
        variant_id=variant_id, year_jalali=year,
    ))[-days:]
    latest = series[-1] if series else None
    if not latest:
        return {"available": False, "reason": "insufficient_clean_history",
                "scope": {"model_id": model_id, "variant_id": variant_id,
                          "year_jalali": year}}
    # Re-based on the first day still inside the window: the stored series is
    # chained from its own first observation, and slicing it without re-basing
    # would show a level that answers a question about a date off the chart.
    base = series[0]["index_value"] or research.BASE_VALUE
    rebased = [
        {**point,
         "date": point["date"].isoformat() if hasattr(point["date"], "isoformat")
                 else point["date"],
         "index_value": round(point["index_value"] / base * research.BASE_VALUE, 2)}
        for point in series
    ]
    return {
        "available": True,
        "scope": {"model_id": model_id, "variant_id": variant_id, "year_jalali": year},
        "base_value": research.BASE_VALUE,
        "latest_index": rebased[-1]["index_value"],
        "change_pct": round((latest["index_value"] / base - 1) * 100, 2),
        "window": {
            "requested_days": days,
            "days": len(rebased),
            "clamped": len(rebased) < days,
            "first_date": rebased[0]["date"],
            "last_date": rebased[-1]["date"],
        },
        "sample": _series_sample(rebased),
        "series": rebased,
    }


def movement_payload(model_id: int, variant_id: int | None, year: int | None,
                     days: int) -> dict:
    """The series alone, cached, for a caller that publishes no coverage badge.

    The followed-car digest asks this question once per trim or model-year scope
    a reader follows, and this is the one figure on the analysis page computed at
    request time rather than read from a stored series — so it wants a cache.
    What it does not want is ``cached_answer``: that pairs the answer with a
    fresh ``_coverage()`` read, which is the heaviest query in the envelope, and
    the digest prints no coverage block to justify it. Measured: routing the
    digest through the view's cache turned each followed trim from one query into
    three.

    A second cache entry rather than sharing the view's, deliberately. The two
    could only share by letting the payload age separately from the coverage
    beside it, which is precisely the drift ``cached_answer`` exists to prevent.
    One extra scan per scope per TTL window is the cheaper mistake.
    """
    return cached(
        cache_key("movement:series", {"model": model_id, "variant": variant_id,
                                      "year": year, "days": days}),
        MARKETS_CACHE_SECONDS,
        lambda: _movement(model_id, variant_id, year, days),
    )


@api_view(["GET"])
@permission_classes([AllowAny])
def movement_view(request):
    """A price index for a scope finer than the three that get persisted.

    `market-index` serves the market, a brand or a model from stored rows. A
    trim or a single model year is computed here on demand from the same daily
    snapshots, because persisting a series per trim would multiply the warm
    tick's writes for a question most sessions never ask.

    Cached for the same reason its siblings are: this is the one endpoint on the
    analysis page that aggregates at request time rather than reading a stored
    series, and the scope picker fires it on every trim and model-year change.
    """
    params = request.query_params
    try:
        model_id = _opt(params, "model", int)
        variant_id = _opt(params, "variant", int)
        year = _model_year(params)
        days = _window_days(params, default=90)
    except ValueError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    if not model_id:
        return Response({"detail": "movement requires ?model="},
                        status=status.HTTP_400_BAD_REQUEST)

    payload, coverage = cached_answer(
        cache_key("movement", {"model": model_id, "variant": variant_id,
                               "year": year, "days": days}), MARKETS_CACHE_SECONDS,
        lambda: _movement(model_id, variant_id, year, days),
    )
    return envelope(request, payload, coverage=coverage)


@api_view(["GET"])
@permission_classes([AllowAny])
def liquidity_view(request, model_id: int):
    """Time-to-delist for a cohort (Kaplan-Meier; still-live listings censored).

    Never described as "sold": the feed cannot distinguish a sale from an expiry
    or a withdrawal.

    ``?variant=`` and ``?year=`` go through ``_opt`` like every other numeric
    parameter on this module. Cast inline they raised straight out of the view,
    so ``?year=abc`` was a 500 — the same shape as the ``?limit=abc`` crash
    ``_leaderboard_limit`` exists to prevent, on the two endpoints that were
    still hand-rolling the cast.
    """
    try:
        variant = _opt(request.query_params, "variant", int)
        year = _year(request.query_params, "year")
    except ValueError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    key = cache_key("research:liquidity", {"model_id": model_id, "variant": variant, "year": year})
    payload, coverage = cached_answer(
        key, OVERVIEW_CACHE_SECONDS,
        lambda: research.survival(model_id=model_id, variant_id=variant, year_jalali=year),
    )
    return envelope(request, payload, coverage=coverage)


@api_view(["GET"])
@permission_classes([AllowAny])
def fair_price_view(request, code: str):
    """Explainable fair-price estimate for one listing, with components.

    404 when there is no such ad, matching its sibling: `/api/ads/ZZZZNOPE/`
    answered 404 while `/api/ads/ZZZZNOPE/fair-price/` answered 200 with
    ``available: false``, so a client could not tell a typo'd code from a real
    car with too few peers — and the screen rendered "not enough data" for a
    listing that does not exist.

    ``insufficient_peers`` stays a 200: that one *is* an answer about a real ad.
    """
    result = pricing.fair_price(code)
    if result.get("reason") == "unknown_or_unverified_ad":
        return Response({"detail": "No Ad matches the given query."},
                        status=status.HTTP_404_NOT_FOUND)
    return envelope(request, result)


@api_view(["GET"])
@permission_classes([AllowAny])
def depreciation_view(request, model_id: int):
    """Median asking price by model year, and retention against the newest.

    ``?variant=`` is parsed by ``_opt`` for the reason given on ``liquidity_view``.
    """
    try:
        variant = _opt(request.query_params, "variant", int)
    except ValueError as exc:
        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    key = cache_key("research:depreciation", {"model_id": model_id, "variant": variant})
    payload, coverage = cached_answer(
        key, OVERVIEW_CACHE_SECONDS,
        lambda: research.depreciation_curve(model_id, variant_id=variant),
    )
    return envelope(request, payload, coverage=coverage)


def _overview_payload() -> dict:
    active = without_high_outliers(pricing.scorable_rows())
    excluded = without_high_outliers(
        verified(Ad.objects).filter(status=Ad.Status.ACTIVE, price_basis_unclear=True)
    )
    return {
        "active_listings": active.count(),
        "instalment_listings": excluded.count(),
        "brands": active.values("brand_id").distinct().count(),
        "models": active.values("model_id").distinct().count(),
        "top_brands": list(
            active.values("brand__name_fa").annotate(n=Count("code")).order_by("-n")[:10]
        ),
    }


@api_view(["GET"])
@permission_classes([AllowAny])
def overview_view(request):
    """Market summary: size, freshness and how much is verifiable."""
    payload, coverage = cached_answer("overview", OVERVIEW_CACHE_SECONDS, _overview_payload)
    return envelope(request, payload, coverage=coverage)


# ---------------------------------------------------------------------------
# Notifier rules (edited from the deal board)
# ---------------------------------------------------------------------------


@api_view(["GET", "PATCH"])
@permission_classes([IsAdminUser])
def notifier_settings(request):
    """Staff only, because there is exactly one of these.

    `NotifierSettings` is a singleton by design — a single-operator tool, not a
    per-user rule table. Left on the default `IsAuthenticated` it let any
    account that had signed up rewrite the operator's alerting for everyone, or
    simply switch it off, from a panel the deal board showed to all of them.
    """
    cfg = NotifierSettings.load()
    if request.method == "GET":
        return Response(NotifierSettingsSerializer(cfg).data)
    serializer = NotifierSettingsSerializer(cfg, data=request.data, partial=True)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    serializer.save()
    return Response(serializer.data)
