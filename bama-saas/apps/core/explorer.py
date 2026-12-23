"""Model-first asking-price evidence. Thin groups remain visible as observations."""

from __future__ import annotations

from collections import defaultdict
from datetime import timedelta

from django.utils import timezone

from apps.core.coverage import coverage_state
from apps.core.models import Model
from apps.core.pricing import (
    MIN_PEERS,
    peer_distribution,
    price_set_rows,
    scorable_rows,
)
from apps.core.quality import NEW, condition_band, plate_class, without_cohort_outliers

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
