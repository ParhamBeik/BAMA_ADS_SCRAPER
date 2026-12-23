"""Model-first asking-price evidence. Thin groups remain visible as observations."""

from __future__ import annotations

import statistics
from collections import defaultdict
from collections.abc import Iterable
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from apps.core.coverage import coverage_state
from apps.core.images import ad_image_paths
from apps.core.models import Ad, Model
from apps.core.pricing import (
    MIN_PEERS,
    dispersion,
    peer_distribution,
    percentile,
    price_range,
    price_set_rows,
    price_tape,
    price_verdict,
    scorable_rows,
)
from apps.core.quality import (
    NEW,
    condition_band,
    peer_band,
    plate_class,
    without_cohort_outliers,
)

PHOTO_TRIES = 8
SIMILAR_ADS = 4
SIMILAR_YEARS = 3  # how many model years either way still counts as similar
RANGE_KEYS = ("count", "p10", "p25", "median", "p75", "p90", "width_pct", "wide", "clusters",
              "old_price_pct", "old_price_days")


def _summary(rows: list[dict]) -> dict:
    # Free-zone and taxi cars are listed and counted but do not set the range,
    # the same split the fair value makes; unless nothing else is on sale.
    priced = [row for row in rows if not row["plate"]] or rows
    prices = [row["current_price"] for row in priced]
    dist = peer_distribution(prices, set_at=[row["price_set_at"] for row in priced])
    return {
        "count": len(rows),
        "thin": len(prices) < MIN_PEERS,
        "asking_range": {k: dist[k] for k in RANGE_KEYS} if dist else None,
        "observed_min": min(prices) if prices else None,
        "observed_max": max(prices) if prices else None,
    }


def _facet(rows: list[dict], key: str, *, name_key: str | None = None) -> list[dict]:
    groups: dict[str | int | None, list[dict]] = defaultdict(list)
    for row in rows:
        groups[row[key]].append(row)
    result = []
    for value, group in groups.items():
        label = group[0].get(name_key) if name_key else value
        result.append({"value": value, "label": label, **_summary(group)})
    return sorted(result, key=lambda row: (-row["count"], str(row["label"])))[:60]


def model_exploration(model_id: int, *, variant_id: int | None = None,
                      year: int | None = None, city_id: int | None = None,
                      condition: str | None = None, mileage_min: int | None = None,
                      mileage_max: int | None = None) -> dict:
    model = Model.objects.select_related("brand").get(pk=model_id)
    # The same population every range is built from: extremes and suspect
    # prices (down payments, likely mis-filed ads) stay out.
    base = price_set_rows(without_cohort_outliers(scorable_rows())).filter(model_id=model_id)
    fields = ("code", "title", "current_price", "variant_id", "variant__name_fa",
              "year_jalali", "mileage", "body_status", "city_id", "city__name_fa",
              "publish_at", "last_seen_at", "price_set_at", "description")
    national = list(base.values(*fields))
    # 0 km is a mileage choice, not a body condition: such a car has no paint
    # by definition, and its peers are other 0 km cars. Body condition only
    # describes, and only filters, used cars.
    for row in national:
        row["plate"] = plate_class(row.pop("description"))
        row["condition_band"] = None if row["mileage"] == 0 else condition_band(row["body_status"])
    if condition == NEW:  # pre-2026-10-13 links
        condition, mileage_min, mileage_max = None, 0, 0
    new_only = mileage_max == 0
    tests = {
        "variant": lambda r: variant_id is None or r["variant_id"] == variant_id,
        "year": lambda r: year is None or r["year_jalali"] == year,
        "city": lambda r: city_id is None or r["city_id"] == city_id,
        "condition": lambda r: condition is None or r["condition_band"] == condition,
        "mileage": lambda r: (
            (mileage_min is None and mileage_max is None) or (
                r["mileage"] is not None
                and (mileage_min is None or r["mileage"] >= mileage_min)
                and (mileage_max is None or r["mileage"] <= mileage_max))),
    }

    def matching(*, but: str | None = None) -> list[dict]:
        """Rows passing every chosen filter except ``but``.

        Each facet counts against the other choices, so its numbers add up to
        what the reader is looking at, and switching within it stays possible.
        """
        return [r for r in national if all(t(r) for k, t in tests.items() if k != but)]

    selected = matching()
    recent = sorted(selected, key=lambda row: row["publish_at"] or timezone.now() -
                    timedelta(days=10000), reverse=True)[:12]
    for row in recent:
        row["image_url"] = f"/api/img/{row['code']}/thumb/"
        row["listing_url"] = f"/listing/{row['code']}"
    coverage = coverage_state()
    return {
        "model": {"id": model.pk, "name": model.name_fa, "brand": model.brand.name_fa},
        "basis": "observed Bama cash asking prices",
        "national": _summary(national),
        # True peers only once trim, year and peer group are all pinned; until
        # then the range mixes cars that are not comparable, and says so. The
        # peer group is pinned by 0 km or, for used cars, by body condition.
        "selected": {**_summary(selected),
                     "strict": (None not in (variant_id, year)
                                and (new_only or condition is not None))},
        "facets": {
            "variants": _facet(matching(but="variant"), "variant_id",
                               name_key="variant__name_fa"),
            "years": _facet(matching(but="year"), "year_jalali"),
            "conditions": _facet([r for r in matching(but="condition") if r["condition_band"]],
                                 "condition_band"),
            "cities": _facet(matching(but="city"), "city_id", name_key="city__name_fa"),
        },
        "ads": recent,
        "evidence": {
            "feed_coverage_complete": coverage.complete,
            "latest_selected_sighting": max(
                (row["last_seen_at"] for row in selected if row["last_seen_at"]),
                default=None,
            ),
            "minimum_for_range": MIN_PEERS,
            "rare_groups_are_valid": True,
        },
        "purchase_price": None,
        "purchase_price_reason": "No validated transaction-price evidence is available.",
    }


def _like_for_like(where: Q) -> dict[tuple, list[tuple[int, str]]]:
    """Asking prices and their ad codes by peer group: model, trim, year, condition and plate.

    The same key and population as ``pricing.strict_peers``, read in one query
    for many groups at once.
    """
    groups: dict[tuple, list[tuple[int, str]]] = defaultdict(list)
    for m, v, y, price, code, km, body, text in (
            without_cohort_outliers(scorable_rows()).filter(where)
            .exclude(variant_id=None).exclude(year_jalali=None)
            .values_list("model_id", "variant_id", "year_jalali", "current_price",
                         "code", "mileage", "body_status", "description")):
        groups[(m, v, y, peer_band(body, km), plate_class(text))].append((price, code))
    return groups


def _photo(ads: list[tuple[int, str]], median: float) -> dict | None:
    """A photo of the group's most typically priced ad that has one."""
    typical = [code for _, code in sorted(ads, key=lambda a: abs(a[0] - median))[:PHOTO_TRIES]]
    rows = Ad.objects.in_bulk(typical)
    for code in typical:
        thumb, gallery = ad_image_paths(rows[code])
        if thumb:
            return {"code": code, "url": gallery[0] if gallery else thumb}
    return None


def model_tape(model_id: int) -> dict:
    """One model's price, told through the group of like cars that shows it best.

    A model mixes trims and years, so its own middle price describes no car. This
    picks one like-for-like group: a trustworthy range first, then used cars,
    then the most ads. ``prices`` are the asks themselves, one dot each.
    """
    model = Model.objects.select_related("brand").get(pk=model_id)
    name = {"id": model.pk, "name": model.name_fa, "brand": model.brand.name_fa}
    ads = _like_for_like(Q(model_id=model_id))
    groups = {}
    for key, rows in ads.items():
        if key[3] and not key[4]:
            prices = [price for price, _ in rows]
            groups[key] = prices, price_range(prices, year_jalali=key[2])
    if not groups:
        return {"available": False, "reason": "insufficient_listings", "model": name}

    def rank(key):
        prices, found = groups[key]
        return (found["confidence"] == "normal", key[3] != NEW, len(prices), key[2])

    best = max(groups, key=rank)
    prices, found = groups[best]
    median = statistics.median(prices)
    return {
        "available": True,
        "model": name,
        "variant": model.variants.get(pk=best[1]).name_fa,
        "year": best[2],
        "condition": best[3],
        **price_tape(prices, found),
        "photo": _photo(ads[best], median),
    }


def usual_prices(ads: Iterable[Ad]) -> dict[str, dict]:
    """Where each ad's peers sit: ``{code: {median, p25, p75, confidence, verdict}}``.

    ``verdict`` is the ad page's own (``median_verdict``), so a card and the page
    it opens never disagree.
    """
    ads = [a for a in ads if None not in (a.model_id, a.variant_id, a.year_jalali)]
    if not ads:
        return {}
    where = Q()
    for m, v, y in {(a.model_id, a.variant_id, a.year_jalali) for a in ads}:
        where |= Q(model_id=m, variant_id=v, year_jalali=y)
    groups = _like_for_like(where)
    out = {}
    for ad in ads:
        prices = [price for price, _ in groups.get((ad.model_id, ad.variant_id, ad.year_jalali,
                             peer_band(ad.body_status, ad.mileage),
                             plate_class(ad.description)), ())]
        if prices:
            median = statistics.median(prices)
            gap = (ad.current_price - median) / median * 100 if ad.current_price else None
            out[ad.pk] = {
                "median": int(median),
                "verdict": price_verdict(gap, dispersion(prices, median)),
                "p25": int(percentile(prices, 25)), "p75": int(percentile(prices, 75)),
                "confidence": price_range(prices, year_jalali=ad.year_jalali)["confidence"],
            }
    return out


def similar_codes(ad: Ad) -> list[str]:
    """The live ads a buyer of this car would look at next, closest first.

    Same model. Same plate kind, then trim, year, condition and asking price
    decide the order, so like-for-like cars come before looser ones. One car per
    dealer, and never this car's own repost.
    """
    if not ad.model_id:
        return []
    qs = without_cohort_outliers(scorable_rows()).filter(model_id=ad.model_id).exclude(pk=ad.pk)
    if ad.year_jalali:
        qs = qs.filter(year_jalali__range=(ad.year_jalali - SIMILAR_YEARS,
                                           ad.year_jalali + SIMILAR_YEARS))
    band, plate = peer_band(ad.body_status, ad.mileage), plate_class(ad.description)
    found = []
    for code, v, y, price, km, body, text, dealer, print_, origin in qs.values_list(
            "code", "variant_id", "year_jalali", "current_price", "mileage", "body_status",
            "description", "dealer_id", "listing_fingerprint", "reposted_from_id"):
        if (code == ad.reposted_from_id or origin == ad.code
                or ad.listing_fingerprint and print_ == ad.listing_fingerprint):
            continue
        found.append((
            plate_class(text) != plate, v != ad.variant_id,
            abs((y or 0) - (ad.year_jalali or 0)), peer_band(body, km) != band,
            abs(price - ad.current_price) if ad.current_price else 0, code, dealer))
    codes, dealers = [], set()
    for *_, code, dealer in sorted(found, key=lambda row: row[:6]):
        if dealer is not None and dealer in dealers:
            continue
        dealers.add(dealer)
        codes.append(code)
        if len(codes) == SIMILAR_ADS:
            break
    return codes
