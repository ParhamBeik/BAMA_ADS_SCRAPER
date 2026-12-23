"""Per-ad ingestion, and the listing lifecycle it drives.

Integration level: ingestion is defined by what lands in Postgres — the upsert,
the deduped version, the change-only price row — so these need the DB.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from datetime import timezone as tz

import pytest
from django.db import DataError, IntegrityError
from django.utils import timezone as djtz

from apps.common.parsing import extract_ad, parse_publish_time
from apps.core.models import (
    Ad,
    AdVersionPhoto,
    Brand,
    City,
    DealScoreCache,
    FetchRun,
    ListingEpisode,
    Model,
    PageCoverage,
    PriceObservation,
    Variant,
)
from apps.core.pricing import compute_deal_scores
from apps.jobs.ingest import (
    image_urls,
    ingest_ad,
    reset_cache,
    reset_price_cache,
)
from apps.jobs.jobs import (
    REQUIRED_MISSED_WINDOWS,
    backfill_images,
    link_reposts,
    mark_inactive,
    sweep_cutoff,
)
from tests.conftest import gallery

NOW = datetime(2026, 8, 8, 12, 0, tzinfo=tz.utc)


def _ing(*args, **kwargs):
    """``ingest_ad`` returning just the ad.

    ``ingest_ad`` returns an ``IngestResult`` rather than the old
    ``(ad, created, price_changed)`` tuple, because the delta fetcher needs to
    know whether a new *version* appeared and the cohort pass needs the affected
    cohort. These two shims keep the tests that only care about the old three
    facts readable.
    """
    return ingest_ad(*args, **kwargs).ad


def _ing3(*args, **kwargs):
    """``ingest_ad`` as the legacy ``(ad, created, price_changed)`` triple."""
    r = ingest_ad(*args, **kwargs)
    return r.ad, r.created, r.price_changed


@pytest.fixture
def known_catalog(db):
    """The brand/model ``make_payload`` uses, already on record and confirmed.

    Ingestion flags any ad that brings a new Brand/Model into existence
    (``unknown_dimension``, see tests/test_catalog_guard.py). On an empty test
    database that is *every* ad, which would drown the assertions below that care
    about verification rules rather than catalog novelty.
    """
    from apps.core.models import Brand, Model

    brand = Brand.objects.create(slug="peugeot", name_fa="پژو", is_confirmed=True)
    Model.objects.create(brand=brand, name_fa="405 دنده ای", is_confirmed=True)
    reset_cache()
    return brand


@pytest.mark.django_db
def test_ingest_normalizes_year_and_zero_mileage(known_catalog, make_payload):
    """The two corruption bugs, pinned at the one place every import path shares.

    Bama sends model years in either calendar (this ad is Gregorian 2025) and
    sends "صفر کیلومتر" for brand-new cars, which the old parse_int(positive=True)
    turned into NULL for ~33% of all ads.
    """
    run = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)
    observed = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)
    payload = make_payload("zerokm1", 15_000_000_000)
    payload["detail"]["year"] = "2025"
    payload["detail"]["mileage"] = "صفر کیلومتر"
    extracted = extract_ad(payload, observed)

    ad = _ing(extracted, run=run, observed_at=observed, publish_at=observed)
    ad.refresh_from_db()

    assert (ad.year_jalali, ad.year_gregorian, ad.year_calendar) == (1404, 2025, "gregorian")
    assert ad.year == 2025, "the raw value stays untouched for provenance"
    assert ad.mileage == 0, "zero-km must be 0, never NULL"
    assert ad.canonical_path
    assert ad.quality_flags == []


@pytest.mark.django_db
def test_ingest_never_persists_a_hard_rejected_ad(make_payload):
    """A lump-sum ad with no price is unusable and unrepairable, so it must not
    reach the Ad table at all — but the payload stays in IngestReject so the rule
    remains replayable if it turns out to be wrong."""
    from apps.core.models import IngestReject

    run = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)
    observed = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)
    payload = make_payload("badprice1", 0)  # lumpsum + price 0 -> hard failure
    extracted = extract_ad(payload, observed)

    ad, created, price_changed = _ing3(
        extracted, run=run, observed_at=observed, publish_at=observed
    )

    assert (ad, created, price_changed) == (None, False, False)
    assert not Ad.objects.filter(code="badprice1").exists()
    reject = IngestReject.objects.get(code="badprice1")
    assert reject.rule == "price_missing_for_lumpsum"
    assert reject.raw_payload, "the payload is retained so the rule can be replayed"


@pytest.mark.django_db
def test_ad_that_turns_bad_is_removed_not_left_stale(make_payload):
    """The re-insertion trap: purging a bad row is pointless if the next fetch
    puts it back, and equally pointless if a row that WAS good and has since gone
    bad keeps its old clean values. Both must resolve to "not in the table"."""
    observed = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)
    run1 = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)
    good = extract_ad(make_payload("flip123", 1_000_000_000), observed)
    ad, created, _ = _ing3(good, run=run1, observed_at=observed, publish_at=observed)
    assert created and ad is not None

    run2 = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)
    reset_price_cache()
    bad = extract_ad(make_payload("flip123", 1_500_000), observed)  # below the floor
    ad2 = _ing(bad, run=run2, observed_at=observed, publish_at=observed)

    assert ad2 is None
    ad_stored = Ad.objects.get(code="flip123")
    assert "price_too_low" in ad_stored.quality_flags
    assert PriceObservation.objects.filter(ad__code="flip123").count() > 0


@pytest.mark.django_db
def test_a_new_ad_without_a_cash_price_or_photo_never_enters_the_catalog(
        known_catalog, make_payload):
    """Price and photo are prerequisites of an ad's existence.

    Negotiable ads (price "0") are 21.6% of the feed; they are refused as having
    no cash price, not quarantined as a broken one.
    """
    from apps.core.models import IngestReject

    run = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)
    observed = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)
    negotiable = make_payload("nego1234", 0)
    negotiable["price"]["type"] = "negotiable"
    no_photo = make_payload("nophoto1", 1_000_000_000)
    no_photo["images"] = []
    for payload in (negotiable, no_photo):
        assert _ing(extract_ad(payload, observed), run=run,
                    observed_at=observed, publish_at=observed) is None

    assert not Ad.objects.filter(code__in=["nego1234", "nophoto1"]).exists()
    assert dict(IngestReject.objects.values_list("code", "rule")) == {
        "nego1234": "cash_price_required", "nophoto1": "photo_missing",
    }


@pytest.mark.django_db
def test_ingest_creates_ad_version_and_price(make_payload):
    run = FetchRun.objects.create(source=FetchRun.Source.BULK_IMPORT)
    observed = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)
    extracted = extract_ad(make_payload("abc001", 1_000_000_000), observed)
    publish_at = parse_publish_time(extracted["publish_phrase"], observed)

    ad, created, price_changed = _ing3(
        extracted, run=run, observed_at=observed, publish_at=publish_at
    )

    assert created and price_changed
    assert ad.current_price == 1_000_000_000
    assert ad.first_seen_at == observed
    assert Ad.objects.count() == 1
    assert ad.versions.count() == 1
    assert PriceObservation.objects.count() == 1


@pytest.mark.django_db
def test_ingest_is_idempotent_unchanged_price(make_payload):
    run = FetchRun.objects.create(source=FetchRun.Source.BULK_IMPORT)
    observed = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)
    payload = make_payload("abc002", 1_000_000_000)
    extracted = extract_ad(payload, observed)
    publish_at = parse_publish_time(extracted["publish_phrase"], observed)

    ingest_ad(extracted, run=run, observed_at=observed, publish_at=publish_at)
    # Re-ingest the identical payload under a new run.
    run2 = FetchRun.objects.create(source=FetchRun.Source.BULK_IMPORT)
    reset_price_cache()
    _, created, price_changed = _ing3(
        extracted, run=run2, observed_at=observed, publish_at=publish_at
    )

    assert created is False  # snapshot upserted, not created
    assert price_changed is False  # change-only price dedup
    assert Ad.objects.count() == 1
    assert PriceObservation.objects.count() == 1


@pytest.mark.django_db
def test_ingest_records_price_change(make_payload):
    observed = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)

    run1 = FetchRun.objects.create(source=FetchRun.Source.BULK_IMPORT)
    e1 = extract_ad(make_payload("abc003", 1_000_000_000), observed)
    ingest_ad(e1, run=run1, observed_at=observed, publish_at=parse_publish_time(e1["publish_phrase"], observed))

    run2 = FetchRun.objects.create(source=FetchRun.Source.BULK_IMPORT)
    later = datetime(2026, 7, 16, 12, 0, tzinfo=timezone.utc)
    reset_price_cache()
    e2 = extract_ad(make_payload("abc003", 1_200_000_000), later)
    _, created, price_changed = _ing3(
        e2, run=run2, observed_at=later, publish_at=parse_publish_time(e2["publish_phrase"], later)
    )

    assert created is False
    assert price_changed is True
    assert Ad.objects.count() == 1
    prices = list(PriceObservation.objects.values_list("price", flat=True).order_by("observed_at"))
    assert prices == [1_000_000_000, 1_200_000_000]


# --- listing-presentation fields --------------------------------------------

@pytest.mark.django_db
def test_presentation_fields_are_promoted_from_the_payload(known_catalog, make_payload):
    """These are the evidence behind an outlier explanation: "priced far under
    its cohort, one photo, a two-line description, unverified seller" is an
    answer; the price alone is only a number."""
    run = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)
    observed = datetime(2026, 8, 8, 12, 0, tzinfo=timezone.utc)
    payload = make_payload("present1", 15_000_000_000)
    payload["detail"].update({
        "image_count": "7",
        "description": "x" * 120,
        "authenticated": True,
        "modified_date": "2026-05-13T12:30:58.32",
    })

    ad = _ing(extract_ad(payload, observed), run=run, observed_at=observed, publish_at=observed)
    ad.refresh_from_db()

    assert ad.image_count == 7
    assert ad.description_length == 120
    assert ad.seller_authenticated is True
    assert ad.source_modified_at is not None


# --- derived flag on the UPDATE path -----------------------------------------

@pytest.mark.django_db
def test_reingest_sets_price_basis_unclear_through_update(known_catalog, make_payload):
    """queryset.update() never calls Ad.save, so the derived flag used to stick.

    An ad first seen as cash that later becomes an instalment listing must flip
    on the next crawl. Leaving the old False is the exact staleness this column
    exists to end — and is what the UPDATE path in ingest used to do.
    """
    observed = datetime(2026, 8, 8, 12, 0, tzinfo=timezone.utc)
    run1 = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)
    payload = make_payload("instal01", 15_000_000_000)
    ad = _ing(extract_ad(payload, observed), run=run1,
              observed_at=observed, publish_at=observed)
    ad.refresh_from_db()
    assert ad.price_basis_unclear is False

    run2 = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)
    reset_price_cache()
    later = datetime(2026, 8, 9, 12, 0, tzinfo=timezone.utc)
    # Title stays the original "پژو، 405" so extract_ad still resolves the
    # known model. The finance vocabulary lives in the description — that is
    # where Bama actually puts instalment terms on lumpsum ads, and it is
    # enough for quality.price_basis_unclear.
    payload["detail"]["description"] = "مبلغ درج شده پیش پرداخت است"
    _ing(extract_ad(payload, later), run=run2, observed_at=later, publish_at=later)

    stored = Ad.objects.get(code="instal01")
    assert stored.price_basis_unclear is True
    assert stored.description.startswith("مبلغ درج شده پیش پرداخت است")


# --- photos ------------------------------------------------------------------
#
# Unit level for the extractor (a pure dict -> tuple function), integration for
# the backfill (its whole subject is rows already in the database).

_CDN = "https://cdn-sth1.bama.ir/uploads/BamaImages/VehicleCarImages"


def _gallery_payload(n: int = 3) -> dict:
    """A payload shaped the way the live feed sends one: gallery at the TOP
    level, a single thumbnail on `detail`."""
    return {
        "detail": {"code": "img1", "image": f"{_CDN}/x/detail.jpg?x-img=resize,w_450"},
        "images": [
            {"large": f"{_CDN}/x/{i}.jpg?x-img=resize,w_600",
             "small": f"{_CDN}/x/{i}.jpg?x-img=resize,w_450",
             "thumb": f"{_CDN}/x/{i}.jpg?x-img=resize,w_90"}
            for i in range(n)
        ],
    }


def test_gallery_is_read_from_the_top_level_not_from_detail():
    """`detail` carries one thumbnail; the gallery is a level up.

    This was handed `detail` alone, so gallery extraction had never applied and
    every listing in the database had at most one photo.
    """
    primary, gallery = image_urls(_gallery_payload(3))

    assert len(gallery) == 3
    assert all("w_600" in url for url in gallery)     # detail-page size
    assert "w_450" in primary                          # card size


def test_a_payload_with_only_detail_image_still_yields_a_photo():
    """The shape behind the 14,658 rows that render "No photo" today."""
    primary, gallery = image_urls(
        {"detail": {"image": f"{_CDN}/x/only.jpg?x-img=resize,w_450"}}
    )
    assert primary.startswith(_CDN)
    assert gallery == [primary]


def test_a_non_bama_host_is_refused():
    primary, gallery = image_urls(
        {"images": [{"large": "https://evil.example.com/x.jpg"}],
         "detail": {"image": "http://cdn-sth1.bama.ir/insecure.jpg"}}
    )
    assert (primary, gallery) == ("", [])


def test_gallery_keeps_all_available_photos():
    _, gallery = image_urls(_gallery_payload(40))
    assert len(gallery) == 40


@pytest.mark.django_db
def test_backfill_fills_photos_from_payloads_already_stored(known_catalog):
    """No re-crawl: the URLs are already inside raw_payload, unread."""
    Ad.objects.create(
        code="backfill1", title="x", current_price=1_000_000_000,
        primary_image_url="", image_urls=[], raw_payload=_gallery_payload(3),
    )

    first = backfill_images()
    assert first["filled"] == 1

    ad = Ad.objects.get(code="backfill1")
    assert ad.primary_image_url
    assert len(ad.image_urls) == 3

    # Idempotent: a filled row is no longer a candidate, so a second pass is a
    # no-op rather than rewriting the same bytes.
    assert backfill_images()["filled"] == 0


@pytest.mark.django_db
def test_backfill_preserves_what_it_cannot_fill(known_catalog):
    """A missing photo must not cascade-delete price and version evidence."""
    Ad.objects.create(
        code="nophoto1", title="x", current_price=1_000_000_000,
        primary_image_url="", raw_payload={"detail": {"code": "nophoto1"}},
    )
    result = backfill_images()

    assert result["filled"] == 0
    assert result["pruned"] == 0
    assert Ad.objects.filter(code="nophoto1").exists()


@pytest.mark.django_db
def test_backfill_fills_and_preserves_unfilled(known_catalog):
    """Photo repair fills recoverable galleries without deleting other ads."""
    Ad.objects.create(
        code="fillme01", title="x", current_price=1_000_000_000,
        primary_image_url="", image_urls=[], raw_payload=_gallery_payload(2),
    )
    Ad.objects.create(
        code="dropme01", title="x", current_price=1_000_000_000,
        primary_image_url="", raw_payload={"detail": {"code": "dropme01"}},
    )

    result = backfill_images()

    assert result == {"scanned": 2, "filled": 1, "pruned": 0, "remaining": 1}
    assert Ad.objects.filter(code="fillme01").exists()
    assert Ad.objects.filter(code="dropme01").exists()


@pytest.mark.django_db
def test_backfill_can_fill_without_pruning(known_catalog):
    """`prune=False` is the dry-run for "what would this remove?"."""
    Ad.objects.create(
        code="nophoto2", title="x", current_price=1_000_000_000,
        primary_image_url="", raw_payload={"detail": {"code": "nophoto2"}},
    )
    result = backfill_images(prune=False)

    assert result["pruned"] == 0
    assert Ad.objects.filter(code="nophoto2").exists()


@pytest.mark.django_db
def test_missing_presentation_fields_stay_null(known_catalog, make_payload):
    """None means "not stated", which is a different fact from zero — a seller
    who wrote no description and one whose description we failed to read must
    stay distinguishable or every average over them is wrong."""
    run = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)
    observed = datetime(2026, 8, 8, 12, 0, tzinfo=timezone.utc)

    ad = _ing(
        extract_ad(make_payload("present2", 15_000_000_000), observed),
        run=run, observed_at=observed, publish_at=observed,
    )
    ad.refresh_from_db()

    assert ad.description_length is None
    assert ad.seller_authenticated is None
    assert ad.source_modified_at is None
    # image_count is NOT in this list any more. It used to be, back when an ad
    # could have no photo at all; `_photo_missing` now makes that unstorable, so
    # when Bama omits the count the gallery we did read is the better answer
    # than None.
    assert ad.image_count == 3


@pytest.mark.django_db
def test_a_malformed_timestamp_never_costs_us_the_ad(known_catalog, make_payload):
    run = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)
    observed = datetime(2026, 8, 8, 12, 0, tzinfo=timezone.utc)
    payload = make_payload("present3", 15_000_000_000)
    payload["detail"]["modified_date"] = "yesterday-ish"

    ad = _ing(extract_ad(payload, observed), run=run, observed_at=observed, publish_at=observed)

    assert ad is not None
    assert ad.source_modified_at is None


def test_source_timestamps_are_read_as_tehran_local():
    """Bama sends a bare local timestamp with no offset. Reading it as UTC would
    shift every value by Tehran's offset — an error that never surfaces because
    the result still looks like a plausible date."""
    from apps.jobs.ingest import parse_source_datetime

    parsed = parse_source_datetime("2026-05-13T12:30:58.32")

    assert parsed.tzinfo is not None
    assert parsed.hour != 12, "a bare local time must not be taken for UTC"

# ---------------------------------------------------------------------------
# One real car, one catalog model — through the reviewed taxonomy
# ---------------------------------------------------------------------------

def _ingest_pairs(make_payload, pairs):
    """``pairs``: (code, brand, label[, trim[, transmission]])."""
    reset_cache()  # the dimension cache outlives a test database
    run = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)
    for code, brand, label, *rest in pairs:
        payload = make_payload(code, 3_000_000_000, brand=brand, model=label,
                               trim=rest[0] if rest else "دنده‌ای")
        if len(rest) > 1:
            payload["detail"]["transmission"] = rest[1]
        _ing(extract_ad(payload, NOW), run=run, observed_at=NOW, publish_at=NOW)
    return {code: Ad.objects.select_related("brand", "model", "variant").get(code=code)
            for code, *_ in pairs}


@pytest.mark.django_db
def test_badge_brand_is_kept_and_maker_is_searchable(make_payload):
    """پراید stays پراید; "سایپا" still finds it through search_text."""
    ads = _ingest_pairs(make_payload, [("saipa01", "پراید", "131"),
                                       ("chery01", "چری", "آریزو 5")])
    assert ads["saipa01"].brand.name_fa == "پراید"
    assert ads["saipa01"].brand.is_confirmed
    assert "سایپا" in ads["saipa01"].search_text
    assert ads["chery01"].brand.name_fa == "چری"


@pytest.mark.django_db
def test_a_different_engine_or_gearbox_is_a_different_model(make_payload):
    """207 TU5 manual, 207 TU5P automatic and RAV4 2.0 / 2.5 are separate cars."""
    ads = _ingest_pairs(make_payload, [
        ("p207tu5m", "پژو", "207", "پانوراما دنده ای TU5", "دنده ای"),
        ("p207tu5a", "پژو", "207", "پانوراما اتوماتیک TU5P", "اتوماتیک"),
        ("p207tu5b", "پژو", "207", "دنده ای TU5", "دنده ای"),
        ("rav4twol", "تویوتا", "راوفور", "2.0 لیتر تک دیفرانسیل", "اتوماتیک"),
        ("rav4twoh", "تویوتا", "راوفور", "2.5 لیتر دو دیفرانسیل", "اتوماتیک"),
    ])
    assert ads["p207tu5m"].model.name_fa == "207 TU5 دنده ای"
    assert ads["p207tu5a"].model.name_fa == "207 TU5P اتوماتیک"
    # Panorama is equipment, not a different car: same model, different variant.
    assert ads["p207tu5b"].model_id == ads["p207tu5m"].model_id
    assert ads["p207tu5b"].variant_id != ads["p207tu5m"].variant_id
    assert ads["rav4twol"].model.name_fa == "راوفور 2.0 لیتر اتوماتیک"
    assert ads["rav4twoh"].model_id != ads["rav4twol"].model_id
    assert ads["p207tu5m"].model.is_confirmed


@pytest.mark.django_db
def test_only_one_car_spelled_two_ways_is_merged(make_payload):
    ads = _ingest_pairs(make_payload, [
        ("fownf7a1", "فونیکس", "تیگو 7 پرو مکس (F7)"),
        ("fownf7b1", "فونیکس", "تیگو 7 پرو مکس (F7 PRO MAX)"),
        ("quicks01", "کوییک", "دنده ای S"), ("quickr01", "کوییک", "دنده ای R"),
        ("cerato01", "کیا", "سراتو"), ("cerato02", "کیا", "سراتو (مونتاژ)"),
    ])
    assert ads["fownf7a1"].model_id == ads["fownf7b1"].model_id
    assert ads["quicks01"].model_id != ads["quickr01"].model_id
    assert ads["quicks01"].model.name_fa == "دنده ای S", "the label already says manual"
    assert ads["cerato01"].model_id != ads["cerato02"].model_id


@pytest.mark.django_db
def test_an_unreviewed_pair_passes_through_and_waits_for_review(make_payload):
    ads = _ingest_pairs(make_payload, [("newpair1", "برند تازه", "مدل تازه")])
    ad = ads["newpair1"]
    assert ad.model.name_fa == "مدل تازه دنده ای"
    assert not ad.model.is_confirmed and not ad.brand.is_confirmed
    assert ad.current_version.classification_state == "needs_review"


# ---------------------------------------------------------------------------
# One bad ad must not take its page — or its run — down with it
# ---------------------------------------------------------------------------

@pytest.mark.django_db
@pytest.mark.parametrize(("error", "rule"), [
    (IntegrityError, "integrity_error"),
    (DataError, "data_error"),
])
def test_an_ad_the_database_refuses_does_not_lose_the_rest_of_the_page(
    known_catalog, monkeypatch, make_payload, error, rule):
    """The failure that ended whole sweeps in production.

    The fetcher ingests a page inside one transaction, so before per-ad
    savepoints a single ad that violated a DB constraint rolled back every
    other ad on the page and failed the run. Observed live as a NOT NULL
    violation on ``description`` and an FK violation on
    ``AdObservation.version_id``.
    """
    from django.db import transaction

    from apps.core.models import IngestReject
    from apps.jobs import ingest as ingest_mod

    real_get_or_create = ingest_mod.AdVersion.objects.get_or_create

    def explode_for_bad_ad(*args, **kwargs):
        if kwargs.get("ad") is not None and kwargs["ad"].code == "bad00002":
            raise error('null value in column "description"')
        return real_get_or_create(*args, **kwargs)

    monkeypatch.setattr(
        ingest_mod.AdVersion.objects, "get_or_create", explode_for_bad_ad
    )

    run = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)
    observed = datetime(2026, 8, 8, 12, 0, tzinfo=timezone.utc)
    codes = ["good0001", "bad00002", "good0003"]

    # One transaction for the whole "page", exactly as the fetcher does it.
    with transaction.atomic():
        results = [
            ingest_ad(
                extract_ad(make_payload(code, 15_000_000_000), observed),
                run=run,
                observed_at=observed,
                publish_at=observed,
            )
            for code in codes
        ]

    assert [r.rejected for r in results] == [False, True, False]
    assert set(Ad.objects.values_list("code", flat=True)) == {"good0001", "good0003"}
    assert IngestReject.objects.filter(
        code="bad00002", rule=rule
    ).exists(), "the bad payload must be quarantined, not silently dropped"


@pytest.mark.django_db
def test_rolled_back_catalog_rows_are_dropped_from_the_cache(
    known_catalog, monkeypatch, make_payload
):
    """A model minted inside a rolled-back savepoint must not be reused.

    The first ad of a never-seen model creates the Model/Variant inside its
    savepoint. If that ad then fails, the rows are gone but ``_DIM_CACHE``
    still held them, so the next ad of the same model pointed at a deleted id
    and the deferred FK check failed the whole page at commit.
    """
    from django.db import IntegrityError, connection, transaction

    from apps.jobs import ingest as ingest_mod

    ingest_mod.reset_cache()
    real_get_or_create = ingest_mod.AdVersion.objects.get_or_create

    def explode_for_first_ad(*args, **kwargs):
        if kwargs.get("ad") is not None and kwargs["ad"].code == "newm0001":
            raise IntegrityError("simulated")
        return real_get_or_create(*args, **kwargs)

    monkeypatch.setattr(ingest_mod.AdVersion.objects, "get_or_create", explode_for_first_ad)

    run = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)
    observed = datetime(2026, 8, 8, 12, 0, tzinfo=timezone.utc)
    with transaction.atomic():
        results = [
            ingest_ad(
                extract_ad(make_payload(code, 15_000_000_000, model="مدل کاملا نو"), observed),
                run=run, observed_at=observed, publish_at=observed,
            )
            for code in ("newm0001", "newm0002")
        ]
        # The page's commit is where the deferred FK check fired.
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

    assert [r.rejected for r in results] == [True, False]
    ad = Ad.objects.get(code="newm0002")
    assert ad.model.name_fa.startswith("مدل کاملا نو")


@pytest.mark.django_db
def test_rolled_back_version_is_dropped_from_the_cache(known_catalog, monkeypatch, make_payload):
    """The FK violation's actual root cause.

    ``_VERSION_CACHE`` holds ``AdVersion`` objects that outlive the transaction
    that made them. When a write rolled back, the cache still handed out a
    version whose row was gone, and the next sighting of that ad inserted an
    observation pointing at a nonexistent id — taking the next run down too.
    """
    from django.db import IntegrityError

    from apps.jobs import ingest as ingest_mod

    observed = datetime(2026, 8, 8, 12, 0, tzinfo=timezone.utc)
    run = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)

    def explode(*args, **kwargs):
        raise IntegrityError("boom")

    monkeypatch.setattr(ingest_mod.AdObservation.objects, "get_or_create", explode)
    ingest_ad(
        extract_ad(make_payload("cached01", 15_000_000_000), observed),
        run=run, observed_at=observed, publish_at=observed,
    )

    assert not [k for k in ingest_mod._VERSION_CACHE if k[0] == "cached01"], (
        "a version created inside a rolled-back savepoint must not stay cached"
    )


@pytest.fixture(autouse=True)
def _reset_ingest_caches():
    """Both ingest caches are process-global and survive test rollback.

    `resolve_dimensions` memoises City/Brand primary keys; after a test's
    transaction rolls back those ids no longer exist, and the next test's insert
    fails on the foreign key.
    """
    from apps.jobs.ingest import reset_cache, reset_price_cache

    reset_cache()
    reset_price_cache()
    yield
    reset_cache()
    reset_price_cache()


@pytest.fixture
def catalog(db):
    brand = Brand.objects.create(slug="peugeot", name_fa="پژو")
    model = Model.objects.create(brand=brand, name_fa="پژو ۲۰۶")
    variant = Variant.objects.create(model=model, name_fa="تیپ ۵")
    city = City.objects.create(name_fa="تهران")
    return {"brand": brand, "model": model, "variant": variant, "city": city}


FEED_DEPTH = 100


def _cover(at, lo=1, hi=FEED_DEPTH, run=None):
    """Record that ranks ``lo..hi`` were fetched at ``at``.

    Coverage, not run status, is what the removal rule reads now, so these
    tests seed PageCoverage directly. ``run`` is shared between calls when a
    test needs one run to contribute several disjoint ranges.
    """
    run = run or FetchRun.objects.create(
        source=FetchRun.Source.LIVE_FETCH,
        status=FetchRun.Status.SUCCEEDED,
        started_at=at,
    )
    PageCoverage.objects.create(
        fetch_run=run,
        page_index=(lo - 1) // 30,
        rank_lo=lo,
        rank_hi=hi,
        ad_count=hi - lo + 1,
        new_count=0,
        changed_count=0,
        fetched_at=at,
    )
    return run


def _ad(catalog, code, last_seen, *, price=1_000_000_000, mileage=100_000,
        seen_recently=False, year_jalali=1399):
    """One ACTIVE listing.

    `seen_recently` decouples "when was this published" from "when did the
    crawler last see it", because this file needs both. The removal tests are
    *about* `last_seen` and pass an arbitrary past instant, which must land on
    the row unchanged. The pricing test needs a cohort that looks live, because
    confidence now reads cohort freshness (`pricing.COHORT_STALE_AFTER`) and a
    cohort last seen weeks ago legitimately reads as stale — so it opts in
    rather than the default quietly rewriting what every other test asserts on.
    """
    return Ad.objects.create(
        code=code, brand=catalog["brand"], model=catalog["model"],
        variant=catalog["variant"], city=catalog["city"],
        year=year_jalali, year_jalali=year_jalali, year_gregorian=year_jalali + 621,
        year_calendar="jalali",
        mileage=mileage, current_price=price,
        publish_at=last_seen, first_seen_at=last_seen - timedelta(days=10),
        last_seen_at=djtz.now() if seen_recently else last_seen,
        status=Ad.Status.ACTIVE,
    )


# ---------------------------------------------------------------------------
# Coverage-based removal
#
# The rule reads accumulated PageCoverage over two consecutive windows, not
# fetch-run status. Windows are relative to wall-clock now, so these seed times
# are offsets from `timezone.now()` rather than the fixed NOW above.
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_no_removal_with_one_covered_window(catalog):
    """The critical safety case: one window must never empty the market.

    A wall-clock rule marks everything REMOVED the moment the crawler stalls
    long enough. The coverage rule must refuse to act, because a single pass
    proves nothing about ads it may have missed to rank shift.

    Refusing to say REMOVED is not the same as saying ACTIVE, though: the ad
    lands in UNVERIFIED, which is what stops the app from advertising a car
    nobody has seen in a month as being for sale.
    """
    now = djtz.now()
    _cover(now - timedelta(hours=2))
    stale = _ad(catalog, "stale001", now - timedelta(days=30))

    mark_inactive()

    stale.refresh_from_db()
    assert stale.status == Ad.Status.UNVERIFIED
    cutoff, n = sweep_cutoff()
    assert cutoff is None
    assert n == 1


@pytest.mark.django_db
def test_no_removal_without_any_coverage(catalog):
    stale = _ad(catalog, "stale002", djtz.now() - timedelta(days=90))
    mark_inactive()
    stale.refresh_from_db()
    assert stale.status == Ad.Status.UNVERIFIED


@pytest.mark.django_db
def test_ad_absent_from_two_covered_windows_is_removed(catalog):
    now = djtz.now()
    _cover(now - timedelta(hours=2))    # recent window
    _cover(now - timedelta(hours=30))   # older window

    gone = _ad(catalog, "gone0001", now - timedelta(hours=50))

    mark_inactive()

    gone.refresh_from_db()
    assert gone.status == Ad.Status.REMOVED
    # removed_at is stamped with the ad's own last sighting, not "now" — that
    # is the best estimate of when it actually left the feed.
    assert gone.removed_at == gone.last_seen_at


@pytest.mark.django_db
def test_ad_seen_inside_the_windows_survives(catalog):
    now = djtz.now()
    _cover(now - timedelta(hours=2))
    _cover(now - timedelta(hours=30))

    survivor = _ad(catalog, "alive001", now - timedelta(hours=3))

    mark_inactive()

    survivor.refresh_from_db()
    assert survivor.status == Ad.Status.ACTIVE


@pytest.mark.django_db
def test_partial_coverage_does_not_authorise_removal(catalog):
    """A window that missed part of the feed proves nothing about it.

    The older window walked the whole feed, so the depth ratchet knows it is
    100 deep; the recent window only reached rank 50. Ranks 51-100 were seen by
    nobody recently, so no ad may be declared gone.
    """
    now = djtz.now()
    _cover(now - timedelta(hours=30), lo=1, hi=FEED_DEPTH)
    _cover(now - timedelta(hours=2), lo=1, hi=50)

    stale = _ad(catalog, "stale003", now - timedelta(days=30))
    mark_inactive()

    stale.refresh_from_db()
    assert stale.status == Ad.Status.UNVERIFIED
    assert sweep_cutoff()[0] is None


@pytest.mark.django_db
def test_coverage_unions_across_several_partial_runs(catalog):
    """The property the whole redesign exists for.

    Four interrupted runs that each walked a quarter of the feed prove exactly
    what one uninterrupted sweep proved. Under the old rule none of these set
    reached_end, so removal detection stalled and delisted ads stayed ACTIVE
    for days — which is what batched listing episodes into lumps.
    """
    now = djtz.now()
    for window_hours in (30, 2):
        at = now - timedelta(hours=window_hours)
        for lo in (1, 26, 51, 76):
            _cover(at, lo=lo, hi=lo + 24)   # a separate run each time

    gone = _ad(catalog, "gone0002", now - timedelta(hours=50))
    mark_inactive()

    gone.refresh_from_db()
    assert gone.status == Ad.Status.REMOVED


@pytest.mark.django_db
def test_days_override_bypasses_coverage_rule(catalog):
    """The escape hatch still works with no coverage on record at all."""
    stale = _ad(catalog, "stale005", djtz.now() - timedelta(days=30))
    mark_inactive(days=1)
    stale.refresh_from_db()
    assert stale.status == Ad.Status.REMOVED


@pytest.mark.django_db
def test_cutoff_is_the_start_of_the_older_window(catalog):
    now = djtz.now()
    _cover(now - timedelta(hours=2))
    _cover(now - timedelta(hours=30))
    cutoff, n = sweep_cutoff()
    assert n == REQUIRED_MISSED_WINDOWS
    # Two 24h windows back, give or take the second spent running the test.
    assert abs((cutoff - (now - timedelta(hours=48))).total_seconds()) < 60


# ---------------------------------------------------------------------------
# Lifecycle timestamps must stay monotonic under out-of-order ingestion
# ---------------------------------------------------------------------------

def _payload(code, price=1_000_000_000):
    return {
        "images": gallery(code),
        "detail": {
            "code": code, "title": "پژو، ۲۰۶", "brand_fa": "پژو",
            "year": "1399", "mileage": "100,000", "type": "car",
            "time": "۲ ساعت پیش", "url": f"https://bama.ir/cad/{code}",
            "location": "تهران", "transmission": "دنده‌ای",
        },
        "price": {"price": str(price), "type": "lumpsum",
                  "payment": "0", "prepayment": "0", "installments": "0"},
    }


@pytest.mark.django_db
def test_stale_observation_does_not_move_last_seen_backwards(catalog):
    """import_history / crawl_gaps replay old pages; the bounds must not follow.

    `observed_at` is not monotonic across ingest calls, and writing it straight
    into last_seen_at put 5,009 production ads in a state where
    last_seen_at < first_seen_at and every duration came out negative.
    """
    from apps.common.parsing import extract_ad
    from apps.jobs.ingest import ingest_ad

    recent = NOW
    older = NOW - timedelta(days=10)
    run = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)

    ingest_ad(extract_ad(_payload("mono0001"), recent), run=run,
              observed_at=recent, publish_at=recent)
    # A second run replaying an OLDER sighting of the same ad.
    run2 = FetchRun.objects.create(source=FetchRun.Source.HISTORY_REPLAY)
    ingest_ad(extract_ad(_payload("mono0001"), older), run=run2,
              observed_at=older, publish_at=older)

    ad = Ad.objects.get(code="mono0001")
    assert ad.last_seen_at == recent      # not dragged back to `older`
    assert ad.first_seen_at == older      # widened to the earliest sighting
    assert ad.last_seen_at >= ad.first_seen_at


@pytest.mark.django_db
def test_stale_observation_does_not_resurrect_a_removed_ad(catalog):
    """A backfill of old pages must not undo mark_inactive_ads."""
    from apps.common.parsing import extract_ad
    from apps.jobs.ingest import ingest_ad

    recent = NOW
    run = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)
    ingest_ad(extract_ad(_payload("mono0002"), recent), run=run,
              observed_at=recent, publish_at=recent)

    Ad.objects.filter(code="mono0002").update(
        status=Ad.Status.REMOVED, removed_at=recent
    )

    run2 = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)
    ingest_ad(extract_ad(_payload("mono0002"), recent - timedelta(days=5)),
              run=run2, observed_at=recent - timedelta(days=5),
              publish_at=recent - timedelta(days=5))

    ad = Ad.objects.get(code="mono0002")
    assert ad.status == Ad.Status.REMOVED
    assert ad.removed_at is not None


@pytest.mark.django_db
def test_fresh_observation_still_reactivates(catalog):
    """The guard must not break the legitimate case: a genuinely re-seen ad."""
    from apps.common.parsing import extract_ad
    from apps.jobs.ingest import ingest_ad

    older = NOW - timedelta(days=5)
    run = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)
    ingest_ad(extract_ad(_payload("mono0003"), older), run=run,
              observed_at=older, publish_at=older)
    Ad.objects.filter(code="mono0003").update(
        status=Ad.Status.REMOVED, removed_at=older
    )

    run2 = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)
    ingest_ad(extract_ad(_payload("mono0003"), NOW), run=run2,
              observed_at=NOW, publish_at=NOW)

    ad = Ad.objects.get(code="mono0003")
    assert ad.status == Ad.Status.ACTIVE
    assert ad.removed_at is None


# ---------------------------------------------------------------------------
# Mileage-adjusted deal score
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_thin_cohort_is_not_scored(catalog):
    """MIN_PEERS=8: a median of seven cars is not a deal board."""
    for i in range(7):
        _ad(catalog, f"thin{i:03d}", NOW, price=1_000_000_000, mileage=100_000)

    compute_deal_scores()

    assert DealScoreCache.objects.count() == 0


@pytest.mark.django_db
def test_a_car_above_its_peers_is_valued_but_is_not_a_deal(catalog):
    """It used to be dropped entirely, which is why the product could say "this
    is cheap" and never "you are being overcharged". It is now valued with a
    negative discount; the *board* is what filters on the sign."""
    for i in range(8):
        _ad(catalog, f"peer{i:03d}", NOW, price=1_000_000_000, mileage=100_000)
    expensive = _ad(catalog, "pricey01", NOW, price=1_200_000_000, mileage=100_000)

    compute_deal_scores()

    row = DealScoreCache.objects.get(ad_id=expensive.code)
    assert row.discount_pct < 0
    assert row.components["verdict"] == "above"
    assert DealScoreCache.objects.filter(discount_pct__gt=0,
                                         ad_id=expensive.code).first() is None


@pytest.mark.django_db
def test_honest_discount_is_scored_with_evidence(catalog):
    # `seen_recently`: confidence reads cohort freshness, and this cohort is
    # meant to be live. Without it the fixture's fixed NOW ages past
    # COHORT_STALE_AFTER and the badge drops a tier for a reason the test is
    # not about.
    for i in range(8):
        _ad(catalog, f"peer{i:03d}", NOW, price=1_000_000_000, mileage=100_000,
            seen_recently=True)
    cheap = _ad(catalog, "bargain1", NOW, price=800_000_000, mileage=100_000,
                seen_recently=True)

    compute_deal_scores()

    row = DealScoreCache.objects.get(ad_id=cheap.code)
    assert row.discount_pct == pytest.approx(20.0, abs=0.5)
    assert row.peer_median == 1_000_000_000
    assert row.components["peer_count"] == 9
    assert row.components["confidence"] == "low"
    assert row.components["fair_value"] > 0
    assert cheap.current_price < row.peer_median


@pytest.mark.django_db
def test_ask_below_half_peer_median_is_not_a_deal(catalog):
    """80M against a 1.7B cohort is a deposit/typo, not a 95% discount."""
    for i in range(8):
        _ad(catalog, f"peer{i:03d}", NOW, price=1_700_000_000, mileage=100_000)
    deposit = _ad(catalog, "deposit1", NOW, price=80_000_000, mileage=100_000)

    compute_deal_scores()

    assert DealScoreCache.objects.filter(ad_id=deposit.code).first() is None


# ---------------------------------------------------------------------------
# Lifecycle: what state an absent ad lands in, and why we think it left
#
# Integration level: the subject is the row that survives a `mark_inactive`
# pass, and the decision depends on stored PageCoverage that no unit test of the
# function alone could supply.
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_an_unverified_ad_resolves_once_coverage_is_proven(catalog):
    """UNVERIFIED is a holding state, not a destination.

    An ad parked there while the crawler was blind must resolve as soon as two
    complete windows exist — otherwise fixing coverage would leave a permanent
    residue of ads stuck in limbo.
    """
    now = djtz.now()
    _cover(now - timedelta(hours=2))
    gone = _ad(catalog, "limbo001", now - timedelta(hours=50))

    mark_inactive()
    gone.refresh_from_db()
    assert gone.status == Ad.Status.UNVERIFIED

    _cover(now - timedelta(hours=30))    # the older window is now covered too
    mark_inactive()

    gone.refresh_from_db()
    assert gone.status == Ad.Status.REMOVED
    assert gone.removed_at == gone.last_seen_at


@pytest.mark.django_db
def test_being_seen_again_clears_the_inference(catalog, make_payload):
    """A car we can see is not "likely sold"."""
    now = djtz.now()
    ad = _ad(catalog, "back0001", now - timedelta(hours=50))
    Ad.objects.filter(code="back0001").update(
        status=Ad.Status.REMOVED, removed_at=now,
        likely_reason=Ad.Reason.SOLD, reason_confidence=Ad.Confidence.MEDIUM,
    )

    run = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH,
                                  status=FetchRun.Status.SUCCEEDED)
    payload = make_payload("back0001", 1_000_000_000)
    ingest_ad(extract_ad(payload, djtz.now()), run=run, observed_at=djtz.now(),
              publish_at=djtz.now())

    ad.refresh_from_db()
    assert ad.status == Ad.Status.ACTIVE
    assert ad.removed_at is None
    assert ad.likely_reason == ""
    assert ad.reason_confidence == ""


@pytest.mark.django_db
def test_a_delisted_ad_without_a_measured_baseline_is_low_confidence(catalog):
    """With no closed-episode history there is no P90 to judge tenure against,
    so "likely sold" is a guess and has to be labelled as one."""
    now = djtz.now()
    _cover(now - timedelta(hours=2))
    _cover(now - timedelta(hours=30))
    gone = _ad(catalog, "guess001", now - timedelta(hours=50))

    mark_inactive()

    gone.refresh_from_db()
    assert gone.likely_reason == Ad.Reason.SOLD
    assert gone.reason_confidence == Ad.Confidence.LOW


@pytest.mark.django_db
def test_a_repost_is_linked_and_the_predecessor_says_so(catalog):
    """Bama issues a new code for a relist, so the pair reads as one removal
    plus one arrival unless something ties them together."""
    now = djtz.now()
    old = _ad(catalog, "orig0001", now - timedelta(days=5))
    Ad.objects.filter(code="orig0001").update(
        status=Ad.Status.REMOVED, listing_fingerprint="samecar",
    )
    new = _ad(catalog, "relist01", now)
    Ad.objects.filter(code="relist01").update(
        listing_fingerprint="samecar", first_seen_at=now - timedelta(days=1),
    )

    assert link_reposts()["linked"] == 1

    new.refresh_from_db()
    old.refresh_from_db()
    assert new.reposted_from_id == "orig0001"
    assert old.likely_reason == Ad.Reason.REPOSTED
    assert old.reason_confidence == Ad.Confidence.HIGH
    # Nothing is merged away: both rows remain independently queryable.
    assert Ad.objects.filter(code__in=["orig0001", "relist01"]).count() == 2


@pytest.mark.django_db
def test_two_live_ads_with_the_same_spec_are_not_fused(catalog):
    """Two identically-specced cars in one city do exist. The predecessor must
    have already left before its successor appeared, or this is not a repost."""
    now = djtz.now()
    _ad(catalog, "twin0001", now)
    _ad(catalog, "twin0002", now)
    Ad.objects.all().update(listing_fingerprint="samecar",
                            first_seen_at=now - timedelta(days=2))

    assert link_reposts()["linked"] == 0
    assert Ad.objects.filter(reposted_from__isnull=False).count() == 0


@pytest.mark.django_db
def test_a_blank_fingerprint_never_matches(catalog):
    """An ad too thin to identify must not be linked to another one just as thin."""
    now = djtz.now()
    _ad(catalog, "thin0001", now - timedelta(days=5))
    Ad.objects.filter(code="thin0001").update(status=Ad.Status.REMOVED)
    _ad(catalog, "thin0002", now)

    assert Ad.objects.filter(listing_fingerprint="").count() == 2
    assert link_reposts()["linked"] == 0


@pytest.mark.django_db
def test_an_unverified_ad_keeps_its_episode_open(catalog):
    """UNVERIFIED means we lost coverage, not that the listing ended.

    Closing the episode here would stamp an ended_at nobody observed — and
    _expiry_threshold_days measures exactly these closed episodes, so unproven
    closures would feed back in as evidence for "likely expired".
    """
    from apps.jobs.jobs import sync_episodes

    now = djtz.now()
    ad = _ad(catalog, "open0001", now - timedelta(hours=50))
    sync_episodes()
    assert ListingEpisode.objects.get(ad=ad).ended_at is None

    _cover(now - timedelta(hours=2))          # one window only -> unprovable
    mark_inactive()
    ad.refresh_from_db()
    assert ad.status == Ad.Status.UNVERIFIED

    sync_episodes()
    assert ListingEpisode.objects.get(ad=ad).ended_at is None

    # Once absence IS proven, the episode closes as normal.
    _cover(now - timedelta(hours=30))
    mark_inactive()
    sync_episodes()
    assert ListingEpisode.objects.get(ad=ad).ended_at is not None


@pytest.mark.django_db
def test_a_crawler_stall_does_not_read_as_an_inventory_collapse(catalog):
    """UNVERIFIED ads still count as market inventory.

    Dropping them would report our own downtime as a shrinking market, and
    market_index is chained arithmetic over these rows.
    """
    from apps.jobs.jobs import daily_snapshot

    now = djtz.now()
    for i in range(3):
        _ad(catalog, f"stall{i:03d}", now - timedelta(hours=50))
    before = daily_snapshot()["ads"]

    _cover(now - timedelta(hours=2))
    mark_inactive()
    assert Ad.objects.filter(status=Ad.Status.UNVERIFIED).count() == 3

    assert daily_snapshot()["ads"] == before


@pytest.mark.django_db
def test_a_long_dead_listing_is_not_called_the_origin_of_a_new_one(catalog):
    """REPOST_WINDOW_DAYS has to bound both sides of the match.

    Windowing only the candidates left the predecessor search running over all
    history, so a matching spec from years ago would be linked to a new ad.
    """
    now = djtz.now()
    ancient = _ad(catalog, "old00001", now - timedelta(days=400))
    Ad.objects.filter(code="old00001").update(
        status=Ad.Status.REMOVED, listing_fingerprint="samecar",
        last_seen_at=now - timedelta(days=400),
    )
    fresh = _ad(catalog, "new00001", now)
    Ad.objects.filter(code="new00001").update(
        listing_fingerprint="samecar", first_seen_at=now - timedelta(days=1),
    )

    assert link_reposts()["linked"] == 0
    fresh.refresh_from_db()
    ancient.refresh_from_db()
    assert fresh.reposted_from_id is None
    assert ancient.likely_reason == ""


@pytest.mark.django_db
def test_pruned_counts_ads_not_cascaded_rows(known_catalog, make_payload):
    """`.delete()` returns every row it reached, which is not the ad count."""
    run = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)
    observed = datetime(2026, 8, 8, 12, 0, tzinfo=timezone.utc)
    # A real ad, so it carries observations/versions/prices that CASCADE.
    _ing(extract_ad(make_payload("cascade1", 1_000_000_000), observed),
         run=run, observed_at=observed, publish_at=observed)
    # Strip the photo from the payload too, or the backfill simply refills it.
    Ad.objects.filter(code="cascade1").update(
        primary_image_url="", image_urls=[], raw_payload={"detail": {"code": "cascade1"}},
    )
    assert PriceObservation.objects.filter(ad__code="cascade1").exists(), "needs cascade rows"

    # History is never deleted as a side effect of photo repair.
    assert backfill_images()["pruned"] == 0
    assert Ad.objects.filter(code="cascade1").exists()
    assert PriceObservation.objects.filter(ad__code="cascade1").exists()


# ===========================================================================
# Universal valuation: the backoff ladder, and the verdict for every car
# ===========================================================================


@pytest.mark.django_db
def test_a_thin_group_gets_an_honest_range_instead_of_other_years(catalog):
    """Peers are like for like. A thin trim+year group is not priced against the
    model's other years; it gets a range from the few real peers, with the ads
    listed so the reader can check it, and no fair value or verdict."""
    from apps.core import pricing

    thin = _ad(catalog, "thin0001", NOW, price=900_000_000, mileage=100_000,
               year_jalali=1399)
    for i in range(2, 5):
        _ad(catalog, f"thin{i:04d}", NOW, price=880_000_000 + i * 10_000_000,
            mileage=100_000, year_jalali=1399)
    for i in range(10):
        _ad(catalog, f"other{i:03d}", NOW, price=1_000_000_000, mileage=100_000,
            year_jalali=1400)

    result = pricing.fair_price(thin.code)

    assert result["available"] is True
    assert result["reason"] == "few_peers"
    assert result["fair_value"] is None and result["verdict"] == "unknown"
    assert result["peer_count"] == 4
    assert result["distribution"]["thin"] is True
    assert result["distribution"]["max"] < 1_000_000_000
    assert sorted(result["peers"]) == ["thin0001", "thin0002", "thin0003", "thin0004"]


@pytest.mark.django_db
def test_an_exact_cohort_is_preferred_over_a_wider_one(catalog):
    """The ladder must stop at the first rung that is thick enough, or every
    car would be judged against the broadest possible comparison."""
    from apps.core import pricing

    target = _ad(catalog, "target01", NOW, price=900_000_000, mileage=100_000,
                 year_jalali=1399)
    for i in range(9):
        _ad(catalog, f"same{i:03d}", NOW, price=1_000_000_000, mileage=100_000,
            year_jalali=1399)
    for i in range(30):
        _ad(catalog, f"other{i:03d}", NOW, price=400_000_000, mileage=100_000,
            year_jalali=1390)

    result = pricing.fair_price(target.code)

    assert result["basis"] == "exact"
    assert result["peer_count"] == 10


@pytest.mark.django_db
def test_the_verdict_scales_with_the_cohort_s_own_spread(catalog):
    """A fixed percentage would call half a tight cohort overpriced and nothing
    in a loose one."""
    from apps.core.pricing import price_verdict

    # 4% over, in a cohort whose typical deviation is 20% — noise.
    assert price_verdict(4.0, 0.20) == "inline"
    # The same 4% in a cohort where cars sit within 1% of each other — real.
    assert price_verdict(4.0, 0.01) == "above"
    assert price_verdict(-9.0, 0.02) == "below"
    assert price_verdict(None, 0.02) == "unknown"


@pytest.mark.django_db
def test_the_most_common_asking_price_is_reported_beside_the_median(catalog):
    """Sellers quote round numbers, so the mode is a real feature of this market
    — but only after rounding, or every price is its own mode."""
    from apps.core.pricing import price_mode

    prices = [1_000_000_000] * 5 + [1_004_000_000] * 3 + [1_500_000_000]
    mode = price_mode(prices)

    # 1.000B and 1.004B are the same asking price to any human reader.
    assert mode["count"] == 8
    assert abs(mode["value"] - 1_000_000_000) < 20_000_000


@pytest.mark.django_db
def test_the_deal_board_still_shows_only_bargains(catalog, staff_client):
    """The cache went universal; the board must not have. `all` has no threshold
    of its own, so without an explicit filter it would become "every listing"."""
    # Published now, not at the module's fixed NOW: the board only shows
    # listings inside its freshness window, and NOW is weeks in the past.
    fresh = djtz.now()
    for i in range(8):
        _ad(catalog, f"peer{i:03d}", fresh, price=1_000_000_000, mileage=100_000,
            seen_recently=True)
    _ad(catalog, "pricey01", fresh, price=1_400_000_000, mileage=100_000,
        seen_recently=True)
    _ad(catalog, "bargain1", fresh, price=800_000_000, mileage=100_000,
        seen_recently=True)

    compute_deal_scores()

    codes = {r["code"] for r in
             staff_client.get("/api/analytics/deal-scores/?band=all").json()["results"]}
    assert "bargain1" in codes
    assert "pricey01" not in codes


@pytest.mark.django_db
def test_only_the_front_photo_is_recorded_for_storage(make_payload):
    """docs/STORAGE-POLICY.md: one local photo per ad; the gallery stays links."""
    run = FetchRun.objects.create(source=FetchRun.Source.BULK_IMPORT)
    extracted = extract_ad(make_payload("front1", 1_000_000_000), NOW)
    ad = _ing(extracted, run=run, observed_at=NOW,
              publish_at=parse_publish_time(extracted["publish_phrase"], NOW))
    photos = list(AdVersionPhoto.objects.filter(version__ad=ad).values_list("position", "source_url"))
    assert photos == [(0, ad.primary_image_url)]
    assert len(ad.image_urls) > 1


@pytest.mark.django_db
def test_an_unchanged_resighting_writes_no_observation(make_payload):
    """docs/STORAGE-POLICY.md: sightings are change-only; a price change still records one."""
    from apps.core.models import AdObservation

    def sight(price, minutes):
        at = NOW + timedelta(minutes=minutes)
        run = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)
        extracted = extract_ad(make_payload("seen01", price), at)
        return _ing(extracted, run=run, observed_at=at,
                    publish_at=parse_publish_time(extracted["publish_phrase"], at))

    sight(1_000_000_000, 0)
    ad = sight(1_000_000_000, 30)
    assert AdObservation.objects.filter(ad=ad).count() == 1
    assert ad.last_seen_at == NOW + timedelta(minutes=30)
    sight(900_000_000, 60)
    assert AdObservation.objects.filter(ad=ad).count() == 2


@pytest.mark.django_db
def test_an_unchanged_resighting_updates_only_last_seen_at(known_catalog, make_payload):
    """Writing every column re-sent the payload JSON and rewrote its TOAST data.

    Also: the ad already points at this version, so it is not re-pointed.
    """
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    def sight(price, minutes):
        at = NOW + timedelta(minutes=minutes)
        run = FetchRun.objects.create(source=FetchRun.Source.LIVE_FETCH)
        extracted = extract_ad(make_payload("seen02", price), at)
        # Fixed: a relative phrase ("2 hours ago") moves publish_at each time.
        return _ing(extracted, run=run, observed_at=at, publish_at=NOW - timedelta(hours=2))

    first = sight(1_000_000_000, 0)
    with CaptureQueriesContext(connection) as ctx:
        ad = sight(1_000_000_000, 30)
    updates = [q["sql"] for q in ctx.captured_queries
               if q["sql"].startswith('UPDATE "catalog_ad"')]
    assert len(updates) == 1, updates
    assert updates[0].startswith('UPDATE "catalog_ad" SET "last_seen_at" = ')
    assert updates[0].split(" WHERE ")[0].count(" = ") == 1  # one column set
    ad.refresh_from_db()
    assert ad.last_seen_at == NOW + timedelta(minutes=30)
    assert ad.current_version_id == first.current_version_id

    # A real change still lands, and only that column plus last_seen_at.
    with CaptureQueriesContext(connection) as ctx:
        sight(900_000_000, 60)
    sets = [q["sql"].split(" WHERE ")[0] for q in ctx.captured_queries
            if q["sql"].startswith('UPDATE "catalog_ad" SET')]
    assert any('"current_price"' in s and '"raw_payload"' in s for s in sets), sets
    assert not any('"title" = ' in s for s in sets), sets
    ad.refresh_from_db()
    assert ad.current_price == 900_000_000


def test_one_range_flags_wide_and_two_clustered_groups():
    from apps.core.pricing import peer_distribution

    tight = peer_distribution([100, 101, 102, 103, 104, 105, 106, 107])
    assert (tight["p25"], tight["p75"], tight["wide"], tight["clusters"]) == (101, 105, False, None)

    lumps = peer_distribution([100] * 6 + [140] * 6)
    assert lumps["wide"] is True
    assert lumps["clusters"] == {"gap_from": 100, "gap_to": 140, "below": 6, "above": 6}

    assert peer_distribution([100, 200]) == {}
    assert peer_distribution([100, 110, 120])["thin"] is True


@pytest.mark.django_db
def test_a_cheap_instalment_ad_and_a_misfiled_ad_stay_out_of_the_range(catalog):
    from apps.core import pricing
    from apps.core.quality import FLAG_SUSPECT_INSTALLMENT, FLAG_SUSPECT_MISFILED

    for i in range(10):
        _ad(catalog, f"y99c{i:04d}", NOW, year_jalali=1399, price=1_000_000_000 + i)
        _ad(catalog, f"y00c{i:04d}", NOW, year_jalali=1400, price=1_300_000_000 + i)
    down = _ad(catalog, "downpay1", NOW, year_jalali=1399, price=500_000_000)
    Ad.objects.filter(code=down.code).update(description="نقد و اقساط تا ۵ سال")
    misfiled = _ad(catalog, "misfile1", NOW, year_jalali=1399, price=1_300_000_005)

    result = pricing.flag_suspects()

    flags = dict(Ad.objects.values_list("code", "cohort_flags"))
    assert FLAG_SUSPECT_INSTALLMENT in flags[down.code]
    assert FLAG_SUSPECT_MISFILED in flags[misfiled.code]
    assert result["installment"] == 1 and result["misfiled"] == 1
    assert pricing.fair_price("y99c0000")["peer_count"] == 10


@pytest.mark.django_db
def test_a_price_too_low_to_be_a_car_leaves_the_list_but_a_cheap_car_stays(catalog, api_client):
    from apps.core import pricing
    from apps.core.quality import FLAG_PRICE_IMPLAUSIBLE

    for i in range(10):
        _ad(catalog, f"peer{i:04d}", NOW, year_jalali=1399, price=1_000_000_000 + i)
    placeholder = _ad(catalog, "plchold1", NOW, year_jalali=1399, price=111_111_111)
    crashed = _ad(catalog, "crashed1", NOW, year_jalali=1399, price=450_000_000)

    assert pricing.flag_suspects()["implausible"] == 1

    flags = dict(Ad.objects.values_list("code", "cohort_flags"))
    assert FLAG_PRICE_IMPLAUSIBLE in flags[placeholder.code]
    assert FLAG_PRICE_IMPLAUSIBLE not in flags[crashed.code]
    listed = api_client.get("/api/ads/?ordering=current_price").json()["results"]
    assert listed[0]["code"] == crashed.code
    assert placeholder.code not in {row["code"] for row in listed}


@pytest.mark.django_db
def test_an_absurd_price_is_flagged_on_too_few_peers_to_quote(catalog):
    from apps.core import pricing
    from apps.core.quality import FLAG_PRICE_IMPLAUSIBLE

    for i in range(5):
        _ad(catalog, f"thin{i:04d}", NOW, price=4_300_000_000)
    absurd = _ad(catalog, "thinlow1", NOW, price=101_000_110)

    assert pricing.flag_suspects()["implausible"] == 1
    absurd.refresh_from_db()
    assert FLAG_PRICE_IMPLAUSIBLE in absurd.cohort_flags


@pytest.mark.django_db
@pytest.mark.parametrize("peers", [5, 12])
def test_a_zero_too_many_is_flagged_but_a_dear_car_is_not(catalog, peers):
    """Five peers are too few for the high-outlier rule; twelve trip it first."""
    from apps.core import pricing
    from apps.core.quality import FLAG_PRICE_IMPLAUSIBLE

    for i in range(peers):
        _ad(catalog, f"norm{i:04d}", NOW, price=2_300_000_000 + i)
    typo = _ad(catalog, "tenfold1", NOW, price=26_000_000_000)
    dear = _ad(catalog, "dearcar1", NOW, price=11_500_000_000)

    pricing.flag_high_outliers()
    assert pricing.flag_suspects()["implausible"] == 1
    for ad in (typo, dear):
        ad.refresh_from_db()
    assert FLAG_PRICE_IMPLAUSIBLE in typo.cohort_flags
    assert FLAG_PRICE_IMPLAUSIBLE not in dear.cohort_flags

    # Corrected by the seller: the warning goes on the next pass.
    Ad.objects.filter(code=typo.code).update(current_price=2_600_000_000)
    pricing.flag_high_outliers()
    assert pricing.flag_suspects()["implausible"] == 0


@pytest.mark.django_db
def test_a_dollar_amount_is_flagged_even_with_nothing_to_compare_it_to(catalog):
    """A Mercedes at 40,000,000 toman was live with one ad in its group."""
    from apps.core import pricing
    from apps.core.quality import FLAG_PRICE_IMPLAUSIBLE

    dollars = _ad(catalog, "dollars1", NOW, price=40_000_000)
    wreck = _ad(catalog, "oldpride", NOW, year_jalali=1383, price=120_000_000)

    assert pricing.flag_suspects()["implausible"] == 1
    for ad in (dollars, wreck):
        ad.refresh_from_db()
    assert FLAG_PRICE_IMPLAUSIBLE in dollars.cohort_flags
    assert FLAG_PRICE_IMPLAUSIBLE not in wreck.cohort_flags


@pytest.mark.django_db
def test_a_model_year_can_be_searched_in_either_calendar(catalog, api_client):
    _ad(catalog, "old00001", NOW, year_jalali=1395)
    _ad(catalog, "new00001", NOW, year_jalali=1402)

    def codes(query):
        response = api_client.get(f"/api/ads/?{query}")
        assert response.status_code == 200, response.content
        return {row["code"] for row in response.json()["results"]}

    assert codes("year_min=1400") == codes("year_min=2021") == {"new00001"}
    assert codes("year_max=2016") == {"old00001"}
    row = api_client.get("/api/ads/new00001/").json()
    assert (row["year_jalali"], row["year_gregorian"]) == (1402, 2023)
    assert api_client.get("/api/analytics/deal-scores/?year=99").status_code == 400
