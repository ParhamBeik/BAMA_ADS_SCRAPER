"""Everything the worker does on a schedule, as plain functions.

Each job takes keyword options and returns a summary dict. The runner in
``pipeline.py`` wraps them in a ``JobRun`` row; nothing here knows about
management commands, stdout capture or cadences.
"""

from __future__ import annotations

import logging
import statistics
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, F, Q
from django.utils import timezone

from apps.common.parsing import image_urls
from apps.core import research
from apps.core.coverage import (
    COVERAGE_REFRESH_HOURS,
    COVERAGE_WINDOW_HOURS,
    coverage_is_complete,
    find_gaps,
    known_feed_depth,
    plan_backfill,
)
from apps.core.locks import TRAIN_LEASE, lease_busy
from apps.core.models import (
    Ad,
    AdObservation,
    AdVersionPhoto,
    ArchivedImage,
    DailyInventorySnapshot,
    DealScoreCache,
    DetailPageCheck,
    FetchRun,
    IngestReject,
    JobRun,
    ListingEpisode,
    MarketIndex,
    PageCoverage,
)
from apps.core.notify import (
    deliver_alerts,
    notify_deals,
    send_alerts,
)
from apps.core.pricing import compute_deal_scores, deal_window, refresh_cohort_deal_scores
from apps.core.quality import verified
from apps.core.research import build_index
from apps.core.sync import sync_rows
from apps.jobs.fetcher import (
    FIRST_PAGE,
    PAGE_SIZE,
    CrawlBlocked,
    _fetch_lease,
    check_gate,
    create_session,
    detail_page_outcome,
    fetch_ad_page_with_backoff,
    fetch_live,
    fetch_page_with_backoff,
    is_waf_block,
    warmup,
)

# Same channel the fetcher and the pipeline write to, so one `docker logs` is
# the whole story of a tick rather than three interleaved ones.
logger = logging.getLogger("bama.worker")

# ---------------------------------------------------------------------------
# Removal detection
# ---------------------------------------------------------------------------
#
# Coverage-based, not wall-clock. Any ad still listed is seen by a pass that
# walks every rank, so "absent from two consecutive complete coverage windows"
# is a *proof* of absence where "not seen for 14 days" was only ever a guess.
#
# Two windows rather than one because a single pass can miss an ad legitimately:
# deletions pull later ads to lower ranks, behind pages the pass already read.
# Requiring two consecutive misses costs one window of latency and removes that
# whole class of false positive.
#
# Safety property: unless BOTH windows are provably complete this marks nothing
# and says so. A stalled crawler must never be read as "the entire inventory
# disappeared" — the failure mode a wall-clock rule has.

REQUIRED_MISSED_WINDOWS = 2

# Sample bounds for the measured expiry threshold. Below the minimum the P90 is
# noise; the maximum keeps the scan bounded on a table that only grows.
MIN_TENURE_SAMPLE = 200
MAX_TENURE_SAMPLE = 20_000


def sweep_cutoff(window_hours: int = COVERAGE_WINDOW_HOURS):
    """``(cutoff, n_complete_windows)``; cutoff is None unless both are complete."""
    now = timezone.now()
    window = timedelta(hours=window_hours)
    recent_start = now - window
    older_start = now - 2 * window

    if not coverage_is_complete(since=recent_start):
        return None, 0
    if not coverage_is_complete(since=older_start, until=recent_start):
        return None, 1
    return older_start, REQUIRED_MISSED_WINDOWS


def _expiry_threshold_days() -> float | None:
    """P90 of closed-episode tenure — the age past which leaving looks like expiry.

    Measured, not assumed. Bama does not publish its listing lifetime, and
    hardcoding a guess would put a number the product asserts as "likely
    expired" entirely at the mercy of whoever typed it. ``None`` when there is
    not enough closed history to say, in which case nothing is called expired.
    """
    tenures = [
        (ended - started).total_seconds() / 86400.0
        for started, ended in ListingEpisode.objects
        .filter(ended_at__isnull=False, started_at__isnull=False)
        .order_by("-ended_at")
        .values_list("started_at", "ended_at")[:MAX_TENURE_SAMPLE]
    ]
    if len(tenures) < MIN_TENURE_SAMPLE:
        return None
    tenures.sort()
    return tenures[min(len(tenures) - 1, int(len(tenures) * 0.9))]


def _infer_reason(ad, expiry_days: float | None, reposted: set[str]) -> tuple[str, str]:
    """``(reason, confidence)`` for one ad that has left the feed.

    Ordered by how much evidence there is. A repost is close to observation — we
    have the replacement listing in hand. Everything below it is a guess, and the
    confidence column says so.
    """
    if ad.code in reposted:
        return Ad.Reason.REPOSTED, Ad.Confidence.HIGH
    if not (ad.first_seen_at and ad.last_seen_at):
        return Ad.Reason.UNKNOWN, Ad.Confidence.LOW
    tenure = (ad.last_seen_at - ad.first_seen_at).total_seconds() / 86400.0
    if expiry_days is not None and tenure >= expiry_days:
        # Sat around as long as the slowest tenth of all listings, then vanished.
        return Ad.Reason.EXPIRED, Ad.Confidence.MEDIUM
    if expiry_days is None:
        # No measured baseline to place this tenure against.
        return Ad.Reason.SOLD, Ad.Confidence.LOW
    return Ad.Reason.SOLD, Ad.Confidence.MEDIUM


def mark_inactive(*, days: int | None = None,
                  window_hours: int = COVERAGE_WINDOW_HOURS) -> dict:
    """Resolve ads that have stopped appearing into REMOVED or UNVERIFIED.

    Two outcomes, because there are two different facts:

    * Coverage over both windows was complete, so the feed was walked end to end
      twice without this ad -> REMOVED, with an inferred ``likely_reason``.
    * The ad is equally absent but coverage could not be proven -> UNVERIFIED.
      Leaving it ACTIVE is the bug this exists to fix: for over a day the app
      showed 546 cars as for sale that nothing had seen in 48 hours, because
      "we cannot prove it is gone" was being rendered as "it is still here".

    Idempotent, and stamps ``removed_at`` with the ad's own ``last_seen_at`` (the
    best estimate of when it left). Re-seeing an ad in either state flips it back
    to ACTIVE (see ``ingest._ad_defaults``). ``days`` is an escape hatch for the
    legacy wall-clock rule.
    """
    now = timezone.now()
    unproven_cutoff = now - REQUIRED_MISSED_WINDOWS * timedelta(hours=window_hours)

    if days is not None:
        cutoff = now - timedelta(days=days)
        basis = f"wall-clock override, last_seen < {cutoff:%Y-%m-%d %H:%M} UTC"
        n_windows = REQUIRED_MISSED_WINDOWS
    else:
        cutoff, n_windows = sweep_cutoff(window_hours)
        basis = (f"absent from {REQUIRED_MISSED_WINDOWS} consecutive {window_hours}h "
                 f"windows (last_seen < {cutoff:%Y-%m-%d %H:%M} UTC)" if cutoff else "")

    if cutoff is None:
        # Cannot prove absence. Say so on the rows themselves rather than
        # leaving them looking live.
        flagged = Ad.objects.filter(
            status=Ad.Status.ACTIVE, last_seen_at__lt=unproven_cutoff
        ).update(status=Ad.Status.UNVERIFIED)
        return {
            "marked": 0, "unverified": flagged, "windows_complete": n_windows,
            "detail": (
                f"only {n_windows} of {REQUIRED_MISSED_WINDOWS} consecutive "
                f"{window_hours}h windows are fully covered; cannot prove an ad is "
                f"gone. Flagged {flagged} unseen ad(s) UNVERIFIED. Run the coverage "
                f"job to close the uncovered ranges."
            ),
        }

    # Both windows are complete, so absence is proven — including for anything
    # parked in UNVERIFIED while coverage was patchy.
    stale = Ad.objects.filter(
        status__in=(Ad.Status.ACTIVE, Ad.Status.UNVERIFIED), last_seen_at__lt=cutoff
    )
    # Which ads first, evidence about them second: on most ticks nothing has
    # left, and both lookups below cost about a second each.
    gone = list(stale.only("code", "first_seen_at", "last_seen_at").order_by())
    expiry_days = _expiry_threshold_days() if gone else None
    reposted: set[str] = set()
    for i in range(0, len(gone), 1000):
        reposted.update(
            Ad.objects.filter(reposted_from_id__in=[ad.code for ad in gone[i:i + 1000]])
            .order_by().values_list("reposted_from_id", flat=True)
        )

    updates, reasons = [], defaultdict(int)
    for ad in gone:
        ad.status = Ad.Status.REMOVED
        ad.removed_at = ad.last_seen_at
        ad.likely_reason, ad.reason_confidence = _infer_reason(ad, expiry_days, reposted)
        # `str()`, not the enum member. This dict is rendered straight into the
        # operator log, where a TextChoices key prints as `Ad.Reason.SOLD` —
        # a Python identifier on a Persian status page.
        reasons[str(ad.likely_reason)] += 1
        updates.append(ad)
    Ad.objects.bulk_update(
        updates, ["status", "removed_at", "likely_reason", "reason_confidence"],
        batch_size=500,
    )

    breakdown = ", ".join(f"{n} {reason}" for reason, n in sorted(reasons.items()))
    return {
        "marked": len(updates), "unverified": 0, "windows_complete": n_windows,
        "reasons": dict(reasons),
        "detail": (f"marked {len(updates)} ad(s) REMOVED — {basis}"
                   + (f" [{breakdown}]" if breakdown else "")),
    }


# ---------------------------------------------------------------------------
# Repost linking
# ---------------------------------------------------------------------------
#
# Bama issues a fresh ad code when a seller delists and relists, so the same car
# reads as one removal plus one arrival. That restarts the tenure clock and
# double-counts a delisting, biasing every survival curve toward "sells fast".
#
# Conservative by construction: this writes a LINK and never merges or deletes,
# so a wrong match costs one UPDATE to undo and no history is lost. The match is
# an exact content fingerprint (see parsing.listing_fingerprint), not a
# similarity score — two identically-specced cars in one city do exist, and a
# fuzzy threshold would quietly fuse them.

REPOST_WINDOW_DAYS = 30


def price_drop_alert(
    *, discount_ratio: float = 0.85, max_anomaly: float = 0.35, limit: int = 50
) -> dict:
    """Cache clean non-dealer ads priced >=15% below ML p50 fair value."""
    from django.core.cache import cache

    from apps.ml.models import AdPrediction

    preds = (
        AdPrediction.objects.select_related("ad", "ad__model", "ad__city")
        .filter(
            ad__status=Ad.Status.ACTIVE,
            ad__dealer__isnull=True,
            ad__is_verified=True,
            ad__price_basis_unclear=False,
            ad__image_dead_at__isnull=True,
            ad__has_high_outlier=False,
            ad__current_price__gt=10_000_000,
            price_p50__gt=0,
        )
        .filter(Q(anomaly_score__isnull=True) | Q(anomaly_score__lte=max_anomaly))
        .order_by("-ad__publish_at")[:500]
    )
    hits = []
    for p in preds:
        ad = p.ad
        if ad.current_price <= p.price_p50 * discount_ratio:
            hits.append({
                "code": ad.code,
                "model": ad.model.name_fa if ad.model_id else "",
                "year": ad.year,
                "price": ad.current_price,
                "fair_p50": p.price_p50,
                "discount_pct": round((1.0 - (ad.current_price / p.price_p50)) * 100.0, 1),
                "city": ad.city.name_fa if ad.city_id else "",
            })
            if len(hits) >= limit:
                break
    cache.set("bama:price_drop_alerts", hits, timeout=1800)
    return {"alerts": len(hits), "detail": f"cached {len(hits)} clean undervalued ads"}


def photo_dedup(*, batch_size: int = 2000) -> dict:
    """Compute perceptual dhashes on archived images to catch dealer reposts."""
    from apps.jobs import photo_archive

    res = photo_archive.backfill_dhash(batch_size=batch_size)
    return {**res, "detail": f"hashed {res['hashed']}/{res['scanned']} archived photos"}


@transaction.atomic
def link_reposts(*, window_days: int = REPOST_WINDOW_DAYS) -> dict:
    """Point newly-seen ads at the delisted ad they appear to be a relist of."""
    from apps.core.models import AdVersionPhoto
    from apps.jobs.photo_archive import dhash_hamming

    since = timezone.now() - timedelta(days=window_days)
    candidates = list(
        Ad.objects.filter(first_seen_at__gte=since, reposted_from__isnull=True)
        .order_by()  # each candidate is matched on its own
        .values_list("code", "listing_fingerprint", "first_seen_at", "model_id", "year")
    )
    if not candidates:
        return {"linked": 0, "detail": "no unlinked ads first seen in the window"}

    # One query for every predecessor of every candidate, then matched in Python:
    # a per-candidate query would be thousands of round trips on a hot path.
    # Newest-departed first, so the first match in the scan below is the closest
    # predecessor and the loop can stop there.
    fps = {fp for _, fp, _, _, _ in candidates if fp}
    prior = defaultdict(list)
    if fps:
        for code, fp, last_seen in (
            Ad.objects.filter(listing_fingerprint__in=fps,
                              status=Ad.Status.REMOVED,
                              # Bounded on BOTH sides. Windowing only the candidates
                              # left the predecessor search running over all history,
                              # so a listing removed two years ago could be called
                              # the origin of an ad posted today purely because the
                              # spec matched — which is a different car, not a
                              # repost, and REPOST_WINDOW_DAYS says so.
                              last_seen_at__gte=since)
            .order_by("-last_seen_at")
            .values_list("code", "listing_fingerprint", "last_seen_at")
        ):
            prior[fp].append((code, last_seen))

    linked, predecessors, matched_codes = [], [], set()
    for code, fp, first_seen, _, _ in candidates:
        if not fp:
            continue
        # `last_seen <= first_seen` is what stops two cars from being fused: a
        # predecessor still live alongside this ad is a different car with the
        # same spec, not the same one relisted.
        match = next(
            (c for c, seen in prior[fp] if c != code and seen <= first_seen), None
        )
        if match is None:
            continue
        linked.append(Ad(code=code, reposted_from_id=match))
        predecessors.append(match)
        matched_codes.add(code)

    # Second pass: match remaining unlinked candidates by primary photo dhash
    # within the same (model_id, year) to catch dealers who slightly resize/re-save.
    remaining = [
        (c, fs, mid, yr)
        for c, _, fs, mid, yr in candidates
        if c not in matched_codes and mid and yr
    ]
    if remaining:
        cand_dhash = dict(
            AdVersionPhoto.objects.filter(
                position=0,
                state=AdVersionPhoto.State.VERIFIED,
                version_id=F("version__ad__current_version_id"),
                version__ad_id__in=[c for c, _, _, _ in remaining],
            )
            .exclude(asset__dhash__in=("", "unreadable"))
            .values_list("version__ad_id", "asset__dhash")
        )
        if cand_dhash:
            model_ids = {mid for c, _, mid, _ in remaining if c in cand_dhash}
            photo_prior = defaultdict(list)
            for p_code, p_mid, p_yr, p_seen, p_dh in (
                AdVersionPhoto.objects.filter(
                    position=0,
                    state=AdVersionPhoto.State.VERIFIED,
                    version_id=F("version__ad__current_version_id"),
                    version__ad__status=Ad.Status.REMOVED,
                    version__ad__last_seen_at__gte=since,
                    version__ad__model_id__in=model_ids,
                )
                .exclude(asset__dhash__in=("", "unreadable"))
                .order_by("-version__ad__last_seen_at")
                .values_list(
                    "version__ad_id",
                    "version__ad__model_id",
                    "version__ad__year",
                    "version__ad__last_seen_at",
                    "asset__dhash",
                )
            ):
                if len(p_dh) == 16:
                    photo_prior[(p_mid, p_yr)].append((p_code, p_seen, p_dh))

            for code, first_seen, mid, yr in remaining:
                dh = cand_dhash.get(code, "")
                if len(dh) != 16:
                    continue
                match = next(
                    (
                        p_code
                        for p_code, p_seen, p_dh in photo_prior[(mid, yr)]
                        if p_code != code and p_seen <= first_seen and dhash_hamming(dh, p_dh) <= 4
                    ),
                    None,
                )
                if match is not None:
                    linked.append(Ad(code=code, reposted_from_id=match))
                    predecessors.append(match)

    if linked:
        Ad.objects.bulk_update(linked, ["reposted_from"], batch_size=500)
        Ad.objects.filter(code__in=predecessors).update(
            likely_reason=Ad.Reason.REPOSTED, reason_confidence=Ad.Confidence.HIGH
        )
    return {"linked": len(linked),
            "detail": f"linked {len(linked)} repost(s) over {window_days}d"}


# ---------------------------------------------------------------------------
# Listing episodes
# ---------------------------------------------------------------------------


@transaction.atomic
def sync_episodes(*, limit: int | None = None, full: bool = False) -> dict:
    """Bring episodes in line with changed ads, or every ad for repair.

    Derived entirely from ``Ad``, so it is idempotent, re-runnable at any time,
    and back-fills history on first run. Deliberately a separate pass rather than
    a hook inside ingestion: an episode ends when an ad stops being seen, which
    is a conclusion no single observation can reach. Runs *after* removal
    marking for the same reason.
    """
    report = {"opened": 0, "reopened": 0, "closed": 0}
    now = timezone.now()
    # No order: an ad has at most one open episode, and the model's default
    # order sorts through a join to the ads.
    open_by_ad = {e.ad_id: e for e in ListingEpisode.objects
                  .filter(ended_at__isnull=True).order_by()}
    known = set(ListingEpisode.objects.order_by().values_list("ad_id", flat=True))

    ads = Ad.objects.all().only(
        "code", "status", "first_seen_at", "last_seen_at", "removed_at", "current_price",
    )
    last_sync = (
        JobRun.objects.filter(name="episodes", status=JobRun.Status.OK)
        .order_by("-finished_at").values_list("finished_at", flat=True).first()
    )
    if not full and last_sync:
        ads = ads.filter(
            Q(last_seen_at__gte=last_sync)
            | Q(code__in=open_by_ad.keys())
            | Q(removed_at__gte=last_sync)
        )
    ads = ads[:limit] if limit else ads.order_by()

    to_create, to_update = [], []
    for ad in ads.iterator(chunk_size=1000):
        episode = open_by_ad.get(ad.code)

        if ad.status == Ad.Status.ACTIVE:
            if episode is None:
                # Either a first sighting, or the ad came back after removal — a
                # reappearance opens a NEW episode rather than resurrecting the
                # old one, because the gap in between is the interesting part.
                seen_before = ad.code in known
                to_create.append(ListingEpisode(
                    ad=ad,
                    started_at=(ad.last_seen_at or now) if seen_before else ad.first_seen_at,
                    first_price=ad.current_price, last_price=ad.current_price,
                ))
                if seen_before:
                    report["reopened"] += 1
                else:
                    report["opened"] += 1
            elif episode.last_price != ad.current_price:
                episode.last_price = ad.current_price
                to_update.append(episode)
        elif ad.status == Ad.Status.UNVERIFIED:
            # Deliberately nothing. An episode ends when a listing is *proven*
            # gone, and UNVERIFIED means the opposite — we lost coverage and
            # cannot say. Closing it here would stamp an ended_at we never
            # observed, and those closed episodes are exactly what
            # _expiry_threshold_days measures, so unproven closures would feed
            # back into the "likely expired" threshold as if they were evidence.
            # The episode stays open until mark_inactive resolves the ad either
            # way.
            pass
        elif episode is not None:
            episode.ended_at = ad.removed_at or ad.last_seen_at or now
            episode.last_price = ad.current_price
            to_update.append(episode)
            report["closed"] += 1
        elif ad.code not in known:
            # Already removed before episodes existed. Its whole life is still
            # derivable, and without this the first backfill would discard every
            # ad that had already left — most of the history, and precisely the
            # population survival analysis is about.
            to_create.append(ListingEpisode(
                ad=ad, started_at=ad.first_seen_at,
                ended_at=ad.removed_at or ad.last_seen_at or now,
                first_price=ad.current_price, last_price=ad.current_price,
            ))
            report["closed"] += 1

    if to_create:
        ListingEpisode.objects.bulk_create(to_create, batch_size=500)
    if to_update:
        ListingEpisode.objects.bulk_update(to_update, ["ended_at", "last_price"], batch_size=500)

    return report


# ---------------------------------------------------------------------------
# Daily cohort snapshot and the market index
# ---------------------------------------------------------------------------


@transaction.atomic
def daily_snapshot() -> dict:
    """Rebuild today's per-cohort inventory rows.

    Idempotent for today: today's rows end up equal to the rebuild, and only
    the ones that differ are written. Aggregated in Python because median has
    no ORM aggregate and the pull is one narrow scan.

    The cohort key must be ``year_jalali``, never the raw mixed-calendar
    ``year``: grouping on `year` split every real cohort into a Jalali half and
    a Gregorian half, so both halves carried a wrong median and no cohort could
    be matched across days by the index that reads these rows.
    """
    today = timezone.now().date()

    groups: dict = defaultdict(lambda: {"prices": [], "new": 0})
    # UNVERIFIED counts as inventory here, unlike on the browse and deal
    # surfaces. Those answer "can I buy this?", where showing an unconfirmed
    # listing is the bug. This answers "how big is the market, at what price",
    # and dropping every ad the crawler temporarily lost sight of would report
    # our own downtime as an inventory collapse — then market_index, which is
    # chained arithmetic over these rows, would publish that collapse as a
    # price move. Same failure DEPENDS_ON exists to prevent.
    rows = verified(Ad.objects).filter(
        status__in=(Ad.Status.ACTIVE, Ad.Status.UNVERIFIED), current_price__gt=0,
        publish_at__isnull=False, year_jalali__isnull=False,
    ).values("model_id", "variant_id", "year_jalali", "current_price", "first_seen_at")
    for r in rows:
        group = groups[(r["model_id"], r["variant_id"], r["year_jalali"])]
        if r["current_price"]:
            group["prices"].append(r["current_price"])
        if r["first_seen_at"] and r["first_seen_at"].date() == today:
            group["new"] += 1

    objs = [
        DailyInventorySnapshot(
            model_id=model_id, variant_id=variant_id, year_jalali=year, date=today,
            ad_count=len(prices), new_count=g["new"],
            median_price=int(statistics.median(prices)),
            mean_price=int(statistics.mean(prices)),
            min_price=min(prices), max_price=max(prices),
        )
        for (model_id, variant_id, year), g in groups.items()
        if (prices := g["prices"])
    ]
    sync_rows(
        DailyInventorySnapshot, objs,
        key=("model_id", "variant_id", "year_jalali", "date"),
        existing=DailyInventorySnapshot.objects.filter(date=today).order_by(),
    )

    return {
        "slices": len(objs), "date": str(today),
        "ads": sum(o.ad_count for o in objs),
        "new_today": sum(o.new_count for o in objs),
    }


MIN_SCOPE_COHORTS = 5


def market_index() -> dict:
    """Rebuild the matched-cohort index for the market and every eligible scope.

    Must run after ``daily_snapshot``: it is chained arithmetic over exactly the
    rows that job writes. Per-brand and per-model series are only built where
    there is something to measure — below ``MIN_SCOPE_COHORTS`` an "index" would be one
    or two cars pretending to be a market.
    """
    def eligible(field: str) -> list:
        # Counted on the most recent snapshot date only: each row there is
        # exactly one live cohort, so a plain row count is the cohort count and
        # it reflects the scope's *current* breadth.
        latest = (
            DailyInventorySnapshot.objects.order_by("-date")
            .values_list("date", flat=True).first()
        )
        if latest is None:
            return []
        return list(
            DailyInventorySnapshot.objects
            .filter(date=latest, median_price__isnull=False, model_id__isnull=False)
            .exclude(**{f"{field}__isnull": True})
            .values(field).annotate(n=Count("id")).filter(n__gte=MIN_SCOPE_COHORTS)
            .values_list(field, flat=True)
        )

    # Every snapshot row, read once: the market series and all segment series
    # are built from it. Each used to read the whole table for itself, 18 times
    # a run.
    market = research.cohort_series(MarketIndex.Scope.MARKET)
    points = build_index(MarketIndex.Scope.MARKET, None, by_date=market)
    scopes = 1
    for slug in eligible("model__brand__slug"):
        points += build_index(MarketIndex.Scope.BRAND, slug)
        scopes += 1
    for model_id in eligible("model_id"):
        points += build_index(MarketIndex.Scope.MODEL, str(model_id))
        scopes += 1

    # Segment axes. Membership is resolved once here and handed to every
    # build_index call: it is one pass over the latest snapshot plus one over
    # the ad table, and re-deriving it per segment would repeat both for each of
    # ~15 segments. See research.cohort_segments for why membership is fixed
    # rather than recomputed per day.
    segments = research.cohort_segments()
    if segments:
        by_axis: dict[str, Counter] = defaultdict(Counter)
        for memberships in segments.values():
            for axis, key in memberships.items():
                by_axis[axis][key] += 1
        for axis in research.SEGMENT_SCOPES:
            for key, cohorts in by_axis.get(axis, {}).items():
                # Same bar the brand and model loops use: below it an "index" is
                # one or two cars pretending to be a segment.
                if cohorts < MIN_SCOPE_COHORTS:
                    continue
                points += build_index(
                    axis, key, by_date=research.segment_series(market, segments, axis, key))
                scopes += 1

    return {"scopes": scopes, "points": points}


def warm_pulse() -> dict:
    """Precompute the home page's answers and hot research tabs so visitors hit Redis."""
    from apps.core import explorer, pricing, pulse, views
    from apps.core.api import cache_key, refresh_answers
    from apps.core.models import MarketIndex

    # The pickers' lists too: a cold miss on brands took 5.6 s (2026-10-29).
    cache.set("catalog:brands", views.brand_rows(), views.CATALOG_CACHE_SECONDS)
    cache.set("catalog:cities", views.city_rows(), views.CATALOG_CACHE_SECONDS)
    models_list = views.browse_models()
    cache.set(views.models_cache_key(), models_list, views.CATALOG_CACHE_SECONDS)

    answers = list(pulse.default_answers())
    answers.append(("overview", views._overview_payload))
    for days in (30, 90):
        k = cache_key(
            "market:index",
            {"scope": MarketIndex.Scope.MARKET, "scope_id": None, "days": days},
        )
        answers.append((
            k,
            lambda d=days: views._market_index_payload(MarketIndex.Scope.MARKET, None, d),
        ))

    top_model_ids = [
        row["id"]
        for row in sorted(models_list, key=lambda r: r.get("ad_count", 0), reverse=True)[:50]
    ]
    for mid in top_model_ids:
        answers.append((
            cache_key("research:depreciation", {"model_id": mid, "variant": None}),
            lambda m=mid: research.depreciation_curve(m, variant_id=None),
        ))
        answers.append((
            cache_key("research:liquidity", {"model_id": mid, "variant": None, "year": None}),
            lambda m=mid: research.survival(model_id=m, variant_id=None, year_jalali=None),
        ))

    warmed = refresh_answers(answers, pulse.PULSE_CACHE_SECONDS)
    pricing.deal_window()
    for mid in top_model_ids[:20]:
        ekey = cache_key(
            "explore",
            {
                "model_id": mid, "variant": None, "year_min": None,
                "year_max": None, "mileage_min": None, "mileage_max": None,
                "transmission": None, "body_type": None, "fuel": None, "city": None,
            },
        )
        if cache.get(ekey) is None:
            cache.set(ekey, explorer.model_exploration(mid), views.EXPLORE_CACHE_SECONDS)
    return {"answers": warmed, "top_models": len(top_model_ids)}


# ---------------------------------------------------------------------------
# Fetch, deal scores, notifications
# ---------------------------------------------------------------------------


def fetch(**opts) -> dict:
    """One live fetch. See ``apps.jobs.fetcher.fetch_live``."""
    run = fetch_live(**opts)
    return {
        "run_id": str(run.pk), "status": run.status, "stop_reason": run.stop_reason,
        "pages": run.pages_fetched, "deepest_rank": run.deepest_rank,
        "reached_end": run.reached_end, "fetched": run.fetched_count,
        "created": run.created_count, "updated": run.updated_count,
        "rejected": run.skipped_count, "price_changes": run.price_change_count,
    }


def _models_from_latest_fetch() -> list[int]:
    run = (
        FetchRun.objects.filter(source=FetchRun.Source.LIVE_FETCH,
                                status=FetchRun.Status.SUCCEEDED)
        .order_by("-finished_at", "-started_at").first()
    )
    if run is None:
        return []
    return list(
        AdObservation.objects.filter(fetch_run=run).exclude(ad__model_id=None)
        .values_list("ad__model_id", flat=True).distinct()
    )


def deal_scores(*, incremental: bool = False, model: int | None = None) -> dict:
    """Rebuild the deal board: all of it, one model, or just what the fetch touched."""
    if not incremental:
        return compute_deal_scores(model_id=model)
    model_ids = _models_from_latest_fetch()
    if not model_ids:
        return {"skipped": True, "detail": "no affected models in latest fetch"}
    return refresh_cohort_deal_scores(model_ids)


def notify(*, dry_run: bool = False) -> dict:
    """Telegram for deals clearing the notifier bars. Must follow ``deal_scores``."""
    return notify_deals(dry_run=dry_run)


def alerts(*, dry_run: bool = False) -> dict:
    """Fill every user's alert feed. Must follow ``deal_scores``.

    Separate from ``notify`` rather than folded into it: that one is the
    operator's single Telegram chat and this one is every user's in-app feed.
    They read the same board through the same matcher, but a Telegram outage
    must not stop a feed row from being written, and neither should be able to
    fail the other.
    """
    return deliver_alerts(dry_run=dry_run)


def alerts_send(*, dry_run: bool = False) -> dict:
    return send_alerts(dry_run=dry_run)


def ml_train(*, only: str | None = None) -> dict:
    """Refit the learned models and let the promotion gate decide what goes live.

    A job like every other one, so "did last night's retrain run, and what did
    it score?" is a ``JobRun`` query rather than a container-log excavation —
    the provenance mechanism already exists and this costs nothing to reuse.

    Imported inside the function on purpose: ``apps.ml.train`` reaches for
    LightGBM and scikit-learn, which live in their own optional extra, and the
    worker must still start on a host that has not installed them. It refuses
    with a reason instead.
    """
    from apps.ml.train import train_all

    return train_all(only=only)


def ml_hpo() -> dict:
    """Run bounded LightGBM hyperparameter search (by hand, not scheduled)."""
    from apps.ml.train import run_hpo_cycle

    return run_hpo_cycle()


def ml_score(*, limit: int | None = None, incremental: bool = False) -> dict:
    """Rescore the live catalogue with whatever models are ACTIVE.

    Must follow ``deal_scores`` for the same reason ``alerts`` does — the two
    tables are read side by side on one card, and a prediction written against
    a board the rebuild has since replaced is a disagreement the reader gets
    blamed for noticing.
    """
    from apps.ml.inference import score_all

    if incremental and lease_busy(TRAIN_LEASE):
        # The train cadence is fitting new models and rescores everything
        # straight after, from rows read once the fit is done.
        return {"skipped": True, "detail": "train cadence is fitting; its full rescore follows"}
    model_ids = _models_from_latest_fetch() if incremental else None
    if incremental and not model_ids:
        return {"skipped": True, "detail": "no affected models in latest fetch"}
    return score_all(limit=limit, model_ids=model_ids)


SOLD_PROBE_BATCH = settings.BAMA_SOLD_PROBE_ADS
SOLD_PROBE_TTL = 6 * 60 * 60
SOLD_PROBE_KEY = "sold_probe:{code}"


def probe_sold() -> dict:
    """Inspect detail pages independently of feed sightings and sale guesses.

    Feed-absence proof takes two 24h windows, so a just-sold car can sit on
    the suggestions grid until then. This checks the served board against the
    detail page (HTTP 410 / "این آگهی فروخته شد") and removes a hit immediately
    with high confidence. Capped and gated so a 403 is a FetchRun block, not a
    hammer on the shared VPS IP.
    """
    check_gate()
    now = timezone.now()
    window = deal_window(now=now)
    qs = (
        DealScoreCache.objects.filter(
            components__deal_status="deal",
            ad__status=Ad.Status.ACTIVE,
            ad__publish_at__gte=now - timedelta(days=window["window_days"]),
        )
        .select_related("ad")
        .order_by("-score")
    )

    run = FetchRun.objects.create(
        source=FetchRun.Source.SOLD_PROBE,
        mode=FetchRun.Mode.DELTA,
        status=FetchRun.Status.RUNNING,
        started_at=now,
    )
    unavailable: list[Ad] = []
    probed = 0
    skipped_recent = 0
    try:
        with _fetch_lease():
            session = create_session(settings.BAMA_COOKIE or None)
            timeout = settings.BAMA_REQUEST_TIMEOUT
            warmup(session, timeout)
            for row in qs.iterator(chunk_size=50):
                if probed >= SOLD_PROBE_BATCH:
                    break
                key = SOLD_PROBE_KEY.format(code=row.ad_id)
                if cache.get(key):
                    skipped_recent += 1
                    continue
                url = row.ad.bama_url
                if not url:
                    continue
                try:
                    status, body = fetch_ad_page_with_backoff(
                        session, url, timeout,
                    )
                except Exception as exc:
                    DetailPageCheck.objects.create(
                        ad=row.ad, fetch_run=run, checked_at=timezone.now(),
                        outcome=(DetailPageCheck.Outcome.BLOCKED if is_waf_block(exc)
                                 else DetailPageCheck.Outcome.ERROR),
                    )
                    if is_waf_block(exc):
                        run.status = FetchRun.Status.FAILED
                        run.stop_reason = FetchRun.StopReason.BLOCKED
                        run.error = str(exc)[:4000]
                        run.finished_at = timezone.now()
                        run.save(update_fields=[
                            "status", "stop_reason", "error", "finished_at",
                        ])
                        raise CrawlBlocked(str(exc)) from exc
                    continue
                outcome = detail_page_outcome(status, body)
                DetailPageCheck.objects.create(
                    ad=row.ad, fetch_run=run, checked_at=timezone.now(),
                    outcome=outcome, http_status=status,
                )
                if outcome in (DetailPageCheck.Outcome.BLOCKED, DetailPageCheck.Outcome.ERROR):
                    continue
                probed += 1
                cache.set(key, 1, SOLD_PROBE_TTL)
                ad = row.ad
                ad.detail_state = outcome
                ad.detail_checked_at = timezone.now()
                Ad.objects.filter(pk=ad.pk).update(
                    detail_state=outcome, detail_checked_at=ad.detail_checked_at,
                )
                if outcome == DetailPageCheck.Outcome.UNAVAILABLE:
                    unavailable.append(ad)

        if unavailable:
            DealScoreCache.objects.filter(ad_id__in=[a.code for a in unavailable]).delete()

        run.status = FetchRun.Status.SUCCEEDED
        run.fetched_count = probed
        run.finished_at = timezone.now()
        run.save(update_fields=["status", "fetched_count", "finished_at"])
    except CrawlBlocked:
        raise
    except Exception as exc:
        run.status = FetchRun.Status.FAILED
        run.stop_reason = FetchRun.StopReason.ERROR
        run.error = str(exc)[:4000]
        run.finished_at = timezone.now()
        run.save(update_fields=["status", "stop_reason", "error", "finished_at"])
        raise

    return {
        "probed": probed,
        "unavailable": len(unavailable),
        "skipped_recent": skipped_recent,
        "run_id": str(run.pk),
    }


# ---------------------------------------------------------------------------
# Rolling coverage repair
# ---------------------------------------------------------------------------
#
# There is no separate all-or-nothing sweep. The deep tail shows up as a gap
# once it ages out of the coverage window, and each tick walks a bounded chunk
# of it, so coverage accumulates across many short runs — none of which has to
# survive start to finish. The old ~936-page sweep completed 11 times in 28
# attempts, which is why removal detection stalled for days.


# How far past the known ceiling to look when coverage is already complete.
PROBE_PAGES = 5


def _budgeted(ranges: list[tuple[int, int]], budget: int) -> list[tuple[int, int]]:
    """Trim page ranges to at most ``budget`` pages, truncating the last one.

    Capping by *range count* bounded nothing — one range can be the entire
    900-page tail. Whatever is left over is simply still a gap next tick.
    """
    out: list[tuple[int, int]] = []
    remaining = budget
    for lo, hi in ranges:
        if remaining <= 0:
            break
        span = hi - lo + 1
        if span <= remaining:
            out.append((lo, hi))
            remaining -= span
        else:
            out.append((lo, lo + remaining - 1))
            remaining = 0
    return out


def coverage(*, since_hours: float = COVERAGE_REFRESH_HOURS, max_pages: int | None = None,
             dry_run: bool = False, **fetch_opts) -> dict:
    """Refetch the feed ranges nobody covered in the recent window.

    The default horizon is the *refresh* one, deliberately shorter than the
    ``COVERAGE_WINDOW_HOURS`` that removal detection is judged over, so repair
    starts with hours to spare instead of at the deadline.
    """
    from django.conf import settings

    if max_pages is None:
        max_pages = settings.BAMA_COVERAGE_CHUNK_PAGES
    since = timezone.now() - timedelta(hours=since_hours)
    max_rank = known_feed_depth()
    gaps = find_gaps(since=since, max_rank=max_rank)
    # Set only on the past-the-ceiling branch below. A refusal there is the
    # feed's answer about its own depth, not a broken crawler — see fetch_live.
    probing = False

    if gaps:
        ranges = _budgeted(plan_backfill(gaps), max_pages)
        plan = f"{len(gaps)} rank gap(s) -> {sum(hi - lo + 1 for lo, hi in ranges)} page(s)"
    elif max_rank is None:
        return {"gaps": 0, "pages": 0, "detail": f"no coverage gaps in the last {since_hours:g}h"}
    else:
        # Coverage is complete, so the only thing left worth learning is whether
        # the feed got deeper — that is how the ratchet grows. Rank r lives on
        # page (r-1)//PAGE_SIZE, so the next unread page is max_rank//PAGE_SIZE,
        # not +1 (an earlier +1 skipped a full page on every probe).
        next_page = max_rank // PAGE_SIZE
        ranges = [(next_page, next_page + PROBE_PAGES - 1)]
        plan = f"no gaps; probing pages {ranges[0][0]}-{ranges[0][1]} past the ceiling"
        probing = True

    if dry_run:
        return {"gaps": len(gaps), "pages": 0, "dry_run": True, "detail": plan}

    total_pages = 0
    affected: set[int] = set()
    for start, end in ranges:
        try:
            run = fetch_live(mode="backfill", start_page=start, end_page=end,
                             probe=probing, **fetch_opts)
        except CrawlBlocked:
            # Stop the whole loop, not just this range: the gate is global, so
            # every remaining range would raise the same thing. The gaps stay
            # uncovered and are re-derived next tick.
            raise
        total_pages += run.pages_fetched
        affected |= getattr(run, "affected_model_ids", set())

    scored = refresh_cohort_deal_scores(affected) if affected else {"refreshed_models": 0}
    return {
        "gaps": len(gaps), "ranges": len(ranges), "pages": total_pages,
        "rescored_models": scored["refreshed_models"], "detail": plan,
    }


# ---------------------------------------------------------------------------
# Feed-depth probe
# ---------------------------------------------------------------------------
#
# "What stops the fetch?" used to be answerable only by reading container logs.
# Over one week every stop was a limit *we* chose — max_ads on delta, the
# coverage chunk budget on backfill, the stale-page rule — except the genuine end
# of the feed. Nothing bama.ir does caps us. This makes that checkable on demand
# instead of inferred, and it is also the fastest way to see the depth ratchet
# disagreeing with reality, which is what froze removal detection.

PROBE_MAX_STEPS = 24


def probe_depth(*, request_timeout: int | None = None) -> dict:
    """Binary-search for the last page that still holds ads. Read-only.

    Doubling out then halving in costs ~log2(pages) requests rather than the
    ~1,160 a linear walk would, and touches no rows: this asks bama.ir where the
    feed ends and compares that with what the ratchet believes.
    """
    from django.conf import settings

    check_gate()
    timeout = int(request_timeout if request_timeout is not None
                  else settings.BAMA_REQUEST_TIMEOUT)
    session = create_session(settings.BAMA_COOKIE or None)
    warmup(session, timeout)
    requests_made = 0

    def has_ads(page: int) -> bool:
        nonlocal requests_made
        requests_made += 1
        return bool(fetch_page_with_backoff(session, page, timeout))

    if not has_ads(FIRST_PAGE):
        return {"ok": False, "detail": "page 0 is empty — the feed itself is unreadable"}

    # Double until an empty page is found, then binary-search the boundary.
    lo, hi = FIRST_PAGE, 1
    for _ in range(PROBE_MAX_STEPS):
        if not has_ads(hi):
            break
        lo, hi = hi, hi * 2
    else:
        return {"ok": False, "detail": f"no empty page within {PROBE_MAX_STEPS} doublings"}

    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if has_ads(mid):
            lo = mid
        else:
            hi = mid

    # `lo` holds ads, `lo + 1` does not, so the feed ends at rank PAGE_SIZE*(lo+1)
    # at the very most.
    observed = PAGE_SIZE * (lo + 1)
    ratchet = known_feed_depth()
    drift = None if ratchet is None else ratchet - observed
    return {
        "ok": True,
        "last_page_with_ads": lo, "first_empty_page": lo + 1,
        "feed_end_rank": observed, "ratchet": ratchet, "ratchet_drift": drift,
        "requests": requests_made,
        "detail": (
            f"feed ends after page {lo} (<= rank {observed}); "
            + ("ratchet unknown" if ratchet is None else
               f"ratchet says {ratchet} ({drift:+d})")
            + f"; {requests_made} request(s). Every other stop reason (max_ads, "
              f"max_pages, stale_pages) is a limit this app sets, not bama.ir."
        ),
    }


# ---------------------------------------------------------------------------
# Housekeeping
# ---------------------------------------------------------------------------

# Storage policy: observations are change-only provenance, read only for the latest run.
PRUNE_DEFAULT_DAYS = 7
# How long a removed ad keeps its stored front photo (decided 2026-10-13): old
# links and saved cars keep their picture for a month, and the archive stays
# bounded instead of growing ~21 MB a day with every removal.
REMOVED_PHOTO_DAYS = 30
# Storage policy: keep 30 days of raw rejected payloads for parser debugging,
# then drop older rows so history_ingestreject stays bounded.
INGEST_REJECT_RETENTION_DAYS = 30
_PRUNE_BATCH = 5000


def _batched_delete(qs) -> int:
    deleted = 0
    pk_name = qs.model._meta.pk.name
    while True:
        ids = list(qs.values_list(pk_name, flat=True)[:_PRUNE_BATCH])
        if not ids:
            break
        n, _ = qs.model.objects.filter(pk__in=ids).delete()
        deleted += n
    return deleted


def prune(*, days: int = PRUNE_DEFAULT_DAYS, dry_run: bool = False) -> dict:
    """Drop aged provenance rows. Keeps Ad and AdVersion (the content history).

    ``PageCoverage`` has a hard retention floor of the depth window, however
    small ``days`` is: those rows *are* the proof of feed coverage, so pruning
    inside that window would lower the ceiling and silently stall removal
    detection.
    """
    from apps.core.coverage import FEED_DEPTH_WINDOW_DAYS

    now = timezone.now()
    cutoff = now - timedelta(days=days)
    coverage_cutoff = min(cutoff, now - timedelta(days=FEED_DEPTH_WINDOW_DAYS))
    reject_cutoff = now - timedelta(days=max(days, INGEST_REJECT_RETENTION_DAYS))

    targets = {
        "observations": AdObservation.objects.filter(observed_at__lt=cutoff),
        "page_coverage": PageCoverage.objects.filter(fetched_at__lt=coverage_cutoff),
        "job_runs": JobRun.objects.filter(started_at__lt=cutoff),
        "ingest_rejects": IngestReject.objects.filter(observed_at__lt=reject_cutoff),
    }
    counts = {
        "days": days, "cutoff": cutoff.isoformat(),
        "coverage_cutoff": coverage_cutoff.isoformat(), "dry_run": dry_run,
    }
    for name, qs in targets.items():
        counts[name] = qs.count() if dry_run else _batched_delete(qs)
    counts.update(prune_photos(now=now, dry_run=dry_run))
    return counts


def prune_photos(*, now=None, dry_run: bool = False) -> dict:
    """Storage policy: one stored photo per ad, kept until 30 days after removal.

    Drops photo rows of old ad versions (only the current front photo is kept)
    and of ads removed more than ``REMOVED_PHOTO_DAYS`` ago, then every archived
    file no row uses any more. A file shared by a kept row stays.
    """
    now = now or timezone.now()
    rows = AdVersionPhoto.objects.filter(
        ~Q(version_id=F("version__ad__current_version_id"))
        | Q(version__ad__status=Ad.Status.REMOVED,
            version__ad__removed_at__lt=now - timedelta(days=REMOVED_PHOTO_DAYS))
    )
    if dry_run:
        kept = AdVersionPhoto.objects.exclude(pk__in=rows.values("pk"))
        return {"photo_rows": rows.count(),
                "photo_files": ArchivedImage.objects.exclude(photo_uses__in=kept).count()}
    counts = {"photo_rows": _batched_delete(rows), "photo_files": 0}
    root = Path(settings.PHOTO_ARCHIVE_ROOT)
    orphans = ArchivedImage.objects.filter(photo_uses__isnull=True)
    while batch := list(orphans.values_list("pk", "relative_path")[:_PRUNE_BATCH]):
        # Row first, then file: a crash in between leaves a stray file for the
        # next run's disk audit, never a row pointing at nothing.
        ArchivedImage.objects.filter(pk__in=[pk for pk, _ in batch],
                                     photo_uses__isnull=True).delete()
        for _, path in batch:
            (root / path).unlink(missing_ok=True)
        counts["photo_files"] += len(batch)
    return counts


_IMAGE_BACKFILL_BATCH = 500


# Sized so every active ad's cover is re-checked about daily from the ~30 min
# warm cadence: 31.5k active ads / 48 ticks ≈ 660. One small ranged GET each.
IMAGE_SWEEP_BATCH = 700
# Stop a tick after this many answers in a row that say nothing: the CDN or
# our egress is in trouble, and pressing on would only add requests to it.
IMAGE_SWEEP_UNKNOWN_STREAK = 20
_IMAGE_SWEEP_WORKERS = 8
_IMAGE_SWEEP_CHUNK = 16


def image_sweep(*, limit: int = IMAGE_SWEEP_BATCH) -> dict:
    """Re-check active ads' cover photos, least recently checked first.

    An ad exists only with a working photo. A definite refusal hides the ad
    (``image_dead_at``) until a later check finds the picture again; unknown
    answers change nothing.
    """
    from apps.core.images import cover_status

    now = timezone.now()
    ads = list(
        Ad.objects.filter(status=Ad.Status.ACTIVE)
        .filter(Q(image_checked_at__isnull=True) |
                Q(image_checked_at__lt=now - timedelta(hours=20)))
        .order_by(F("image_checked_at").asc(nulls_first=True))
        .only("code", "primary_image_url", "image_urls", "image_dead_at")[:limit]
    )
    counts: Counter = Counter()
    # Codes by what the check means for the row.
    alive: list[str] = []
    newly_dead: list[str] = []
    still_dead: list[str] = []
    streak = 0
    stopped = False
    with ThreadPoolExecutor(max_workers=_IMAGE_SWEEP_WORKERS) as pool:
        for i in range(0, len(ads), _IMAGE_SWEEP_CHUNK):
            chunk = ads[i:i + _IMAGE_SWEEP_CHUNK]
            urls = [ad.primary_image_url or next(iter(ad.image_urls or []), "") for ad in chunk]
            verdicts = list(pool.map(cover_status, urls))
            for ad, verdict in zip(chunk, verdicts, strict=True):
                counts[verdict] += 1
                if verdict == "unknown":
                    streak += 1
                    if streak >= IMAGE_SWEEP_UNKNOWN_STREAK:
                        counts["stopped_early"] = 1
                        stopped = True
                        break
                    continue
                streak = 0
                if verdict == "alive":
                    alive.append(ad.code)
                else:
                    (still_dead if ad.image_dead_at else newly_dead).append(ad.code)
            if stopped:
                break
    # Three plain updates instead of one CASE branch per row: the rows of a group
    # all get the same values, and the CASE form took 5 s per 200 rows.
    checked_at = timezone.now()
    for codes, values in (
        (alive, {"image_dead_at": None}),
        (newly_dead, {"image_dead_at": checked_at}),
        (still_dead, {}),
    ):
        if codes:
            Ad.objects.filter(code__in=codes).update(image_checked_at=checked_at, **values)
    return dict(counts)


def backfill_images(*, limit: int | None = None, prune: bool = False) -> dict:
    """Refill the image columns from payloads without deleting history.

    The image columns were added after most of the catalog was ingested, and
    they only refill when an ad is next *observed* — so 36,914 of 81,490
    production rows render "No photo" while ~78% of them carry a perfectly good
    CDN URL inside their own ``raw_payload``. Nothing needs re-crawling.

    A missing current URL cannot justify cascading deletion of earlier priced
    versions and observations. Admission state determines catalog visibility.

    Runs through the same ``image_urls`` the live path uses, so a row filled
    here and a row filled by a fetch cannot disagree. Idempotent: it only reads
    rows that have no primary image, and a second pass over a filled row is a
    no-op.

    ``prune`` remains accepted for existing callers but never deletes evidence.
    """

    qs = (
        Ad.objects.filter(primary_image_url="", raw_payload__isnull=False)
        .order_by("code")
    )
    scanned = filled = 0
    batch: list[Ad] = []
    for ad in qs.only("code", "raw_payload", "image_count").iterator(
        chunk_size=_IMAGE_BACKFILL_BATCH
    ):
        if limit is not None and scanned >= limit:
            break
        scanned += 1
        primary, gallery = image_urls(ad.raw_payload or {})
        if not primary:
            continue
        ad.primary_image_url = primary[:500]
        ad.image_urls = gallery
        # Only when the payload never carried a count of its own: Bama's
        # image_count is what the *ad* has, which can exceed a partial gallery.
        if not ad.image_count:
            ad.image_count = len(gallery) or None
        batch.append(ad)
        filled += 1
        if len(batch) >= _IMAGE_BACKFILL_BATCH:
            Ad.objects.bulk_update(
                batch, ["primary_image_url", "image_urls", "image_count"]
            )
            batch = []
    if batch:
        Ad.objects.bulk_update(batch, ["primary_image_url", "image_urls", "image_count"])

    return {"scanned": scanned, "filled": filled, "pruned": 0,
            "remaining": Ad.objects.filter(primary_image_url="").count()}


def reap_orphan_runs(*, now=None) -> dict:
    """Fail every RUNNING fetch/job. Safe at worker boot: nothing is live yet."""
    now = now or timezone.now()
    return {
        "fetch_runs": FetchRun.objects.filter(status=FetchRun.Status.RUNNING).update(
            status=FetchRun.Status.FAILED, stop_reason=FetchRun.StopReason.INTERRUPTED,
            finished_at=now, error="orphaned: process exited while this run was still RUNNING",
        ),
        "job_runs": JobRun.objects.filter(status=JobRun.Status.RUNNING).update(
            status=JobRun.Status.FAILED, finished_at=now,
            error="orphaned: process exited while this job was still RUNNING",
        ),
    }
