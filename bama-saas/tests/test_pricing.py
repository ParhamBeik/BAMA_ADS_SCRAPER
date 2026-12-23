"""What a car is worth, and everything that quotes the number.

Unit tests for the pure predicates and estimators; integration tests wherever
the subject is a queryset over stored rows — the deal board and the notifier are
both exactly that, so the only honest check builds a real cohort.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from django.utils import timezone as djtz

from apps.core import notify as N
from apps.core import pricing as FP
from apps.core import research as R
from apps.core.models import (
    Ad,
    Brand,
    City,
    DealScoreCache,
    ListingEpisode,
    Model,
    NotifiedAd,
    NotifierSettings,
    PriceObservation,
    Variant,
)
from apps.core.pricing import compute_deal_scores
from apps.core.quality import (
    CLEAN,
    COSMETIC,
    PAINTED,
    STRUCTURAL,
    condition_band,
    condition_discounted,
    plate_class,
    price_basis_unclear,
    red_flags,
)

NOW = datetime(2026, 8, 14, 12, 0, tzinfo=timezone.utc)


# --- the predicate -----------------------------------------------------------

@pytest.mark.parametrize("text", [
    "مبلغ فوق، پیش پرداخت است",
    "ثبت نام محدود خودرو ۲۱۲، پرداخت طی چند مرحله",
    "پیش‌فروش با تحویل ۳ ماهه",
    "پرداخت ۳ مرحله ای برای اطلاعات بیشتر تماس بگیرید",
    "حواله کوئیک استاندارد ۸۵ گانه",
    "صفر خشک تحویل ۶۰روزه قیمت قطعی",
    "تحویل 60 روز کاری / قرارداد رسمی",
])
def test_finance_vocabularies_are_all_caught(text):
    """Each of these appeared verbatim on a row the old board ranked top-15."""
    assert price_basis_unclear(description=text)


def test_the_structured_field_is_honoured_when_bama_sets_it():
    assert price_basis_unclear(price_type="installment")
    assert price_basis_unclear(prepayment=500_000_000)


def test_bama_labels_most_of_them_lumpsum():
    """Why the text rule exists at all.

    Dealers type the down payment into the cash-price box, so the structured
    field alone caught 41 of 200 contaminated rows where the text caught 148.
    """
    assert price_basis_unclear(
        price_type="lumpsum", description="پیش پرداخت ۵۰٪، اقساط ۳۶ ماهه"
    )


@pytest.mark.parametrize("text", [
    # The commonest dealer boilerplate on Bama, and it says *cash only*.
    "معاوضه و اقساط نداریم فقط فروش نقدی",
    # Optional financing on a car whose listed price is the full cash price.
    "امکان فروش اقساطی نصف نقد الباقی ۱۲ ماه با چک صیادی",
    "فروش با لیزینگ بدون ضامن",
    "عاملیت فروش تمام خودروهای وارداتی",
    # "Delivered two days ago" is not a delivery lead time.
    "تحویل 2 روز پیش فرمان برقی",
    "بسیار تمیز، تمام رنگ‌ها سالم، کولر و فنی سلامت، فوری فروشی",
    "کیربوکس جدید، بیمه ۶ ماه، فنی درجه یک",
    "تودوزی نو، صندلی نو",
])
def test_clean_private_listings_survive(text):
    """The false-positive side, and the one that costs the product real deals.

    Measured cost of this rule on the healthy part of the board was 4% of the
    0–5% discount band; a rule that ate ordinary listings would be worse than
    the bug it fixes.
    """
    assert not price_basis_unclear(description=text)


@pytest.mark.parametrize("text", [
    "مدل ۹۷ تصادفی که قبل تصادف هیچ رنگی نداشته",
    "احتیاج به صافکاری دارد",
    "دوررنگ به دلیل زیبایی",
    "تمامی مناطق آزاد، تحویل فوری",
])
def test_condition_is_flagged_but_never_excluded(text):
    """A تصادفی car is really for sale at really that price.

    The cohort key is (model, variant, year) and has no condition dimension, so
    the gap is real and unexplained — the reader needs telling, not protecting.
    """
    assert condition_discounted(description=text)
    assert not price_basis_unclear(description=text)


# --- the condition band, in Python and in SQL --------------------------------
#
# `condition_band` decides a band in Python; `condition_band_q` decides the same
# band in SQL for the filter, the distribution and the budget shortlist. Two
# implementations of one rule is exactly the shape that drifts, and it drifts
# silently: a mismatch does not raise, it quietly returns a different set of cars
# than the label on the screen claims. These 19 strings are every `body_status`
# value present in production, so the agreement is checked on real data.

# The value, the band it must land in, and the production row count behind it.
# Carrying the expected band here rather than only the string is what makes this
# a statement of the classification instead of a list of inputs: `quality.py`
# used to assert the same table in an `if __name__ == "__main__"` block that
# nothing ever ran, and by the time it was found it claimed COSMETIC for the
# three multi-spot values the shipped ladder calls PAINTED. A rule table with no
# executed check drifts into describing code that no longer exists.
#
# Counts re-measured against production 2026-09-04 (82,700 ads): still exactly
# these 19 values and no twentieth, so nothing is falling through to "unknown".
# The counts are context for how much each rule is worth, not assertions — they
# move every crawl tick, and a test that pinned them would fail nightly.
BODY_STATUS_BANDS = (
    ("بدون رنگ", CLEAN),             # 61,315
    ("یک لکه رنگ", COSMETIC),        #  3,962
    ("صافکاری بدون رنگ", COSMETIC),  #  1,958 — contains "بدون رنگ"
    ("خط و خش جزئی", COSMETIC),      #  1,936
    ("چند لکه رنگ", PAINTED),        #  3,636
    ("دو لکه رنگ", PAINTED),         #  3,217
    ("دور رنگ", PAINTED),            #  2,103
    ("گلگیر رنگ", PAINTED),          #    887
    ("کامل رنگ", PAINTED),           #    658
    ("یک درب رنگ", PAINTED),         #    377
    ("کاپوت رنگ", PAINTED),          #    355
    ("دو درب رنگ", PAINTED),         #    242
    ("کاپوت تعویض", STRUCTURAL),     #    714 — paint word absent
    ("گلگیر تعویض", STRUCTURAL),     #    681
    ("درب تعویض", STRUCTURAL),       #    409
    ("اتاق تعویض", STRUCTURAL),      #    106
    ("تصادفی", STRUCTURAL),          #    116
    ("سوخته", STRUCTURAL),           #     18
    ("اوراقی", STRUCTURAL),          #     10
    # Two Bama has not shipped yet — the bands are derived from keywords rather
    # than an exact list precisely so these land somewhere sensible — and one it
    # never will, which must read as "no opinion" and never as CLEAN.
    ("سه لکه رنگ", PAINTED),
    ("سپر تعویض", STRUCTURAL),
    ("نامشخص", None),
)

ALL_BODY_STATUSES = tuple(value for value, _ in BODY_STATUS_BANDS)


@pytest.mark.parametrize(("body_status", "expected"), BODY_STATUS_BANDS)
def test_every_production_body_status_lands_in_its_measured_band(body_status, expected):
    """The ladder, pinned on real data.

    The market prices these monotonically — a full respray trades ~16.5% under
    its cohort, دور رنگ ~9%, a single spot ~1.4% — so a reordering that moves
    55k clean cars into PAINTED changes every price on the site.
    """
    assert condition_band(body_status) == expected


@pytest.mark.parametrize("body_status", ["", None])
def test_a_missing_body_status_is_no_opinion_never_clean(body_status):
    """Guessing CLEAN on an unknown value is the bug the bands exist to fix."""
    assert condition_band(body_status) is None


@pytest.mark.parametrize(("body_status", "flagged"), [
    ("کامل رنگ", True),
    ("کاپوت تعویض", True),
    ("یک لکه رنگ", True),
    ("بدون رنگ", False),
    ("", False),
])
def test_the_structured_field_alone_decides_the_condition_badge(body_status, flagged):
    """`body_status` is the strong signal and the description regex is the weak one.

    Bama populates this column on 100% of ads and sellers mostly do not repeat
    themselves in the prose, so a clean description with a painted body_status
    must still badge — measured, the regex fires on only 2,133 of the 7,907
    active ads whose column already declares damage.
    """
    assert condition_discounted(body_status=body_status) is flagged


@pytest.mark.django_db
def test_the_sql_condition_filter_agrees_with_the_python_one():
    """Every production body_status lands in the same band both ways.

    The ordering inside `_BAND_RULES` is load-bearing and non-obvious —
    "صافکاری بدون رنگ" contains "بدون رنگ", "بدون رنگ" contains "رنگ", and
    PAINTED appears twice because the last rule is a catch-all. A hand-written
    SQL translation of that gets one of those backwards sooner or later, which
    is why `condition_band_q` is derived from the rules rather than restated.
    """
    from apps.core.quality import CONDITION_BANDS, condition_band, condition_band_q

    brand = Brand.objects.create(slug="cb", name_fa="برند")
    model = Model.objects.create(brand=brand, name_fa="مدل")
    for i, status in enumerate(ALL_BODY_STATUSES):
        Ad.objects.create(code=f"cb{i}", brand=brand, model=model,
                          body_status=status, current_price=1_000_000_000,
                          publish_at=NOW, year_jalali=1399)

    for band in CONDITION_BANDS:
        in_sql = set(
            Ad.objects.filter(condition_band_q(band)).values_list("body_status", flat=True)
        )
        in_python = {s for s in ALL_BODY_STATUSES if condition_band(s) == band}
        assert in_sql == in_python, f"{band}: SQL {in_sql} != Python {in_python}"


@pytest.mark.django_db
def test_an_unknown_condition_band_selects_nothing_not_everything():
    """An empty Q() passed to filter() is a no-op.

    Which would return the whole scope under a label saying it had been narrowed
    to one band — the failure that is worse than an error, because it looks like
    an answer.
    """
    from apps.core.quality import condition_band_q

    brand = Brand.objects.create(slug="cbu", name_fa="برند")
    Ad.objects.create(code="cbu1", brand=brand, body_status="بدون رنگ",
                      current_price=1_000_000_000, publish_at=NOW)
    assert Ad.objects.filter(condition_band_q("nonsense")).count() == 0


# --- the exclusion ------------------------------------------------------------

@pytest.fixture
def cohort(db):
    brand = Brand.objects.create(slug="peugeot", name_fa="پژو", is_confirmed=True)
    model = Model.objects.create(brand=brand, name_fa="207", is_confirmed=True)
    variant = Variant.objects.create(model=model, name_fa="پانوراما")
    city = City.objects.create(name_fa="تهران")

    def make(code, price, **kw):
        return Ad.objects.create(
            code=code, brand=brand, model=model, variant=variant, city=city,
            year_jalali=1402, mileage=50_000, current_price=price,
            status=Ad.Status.ACTIVE, title=kw.pop("title", "پژو، 207"),
            first_seen_at=NOW - timedelta(days=5), last_seen_at=NOW, publish_at=NOW,
            **kw,
        )

    # Ten peers at 2B so the cohort clears MIN_PEERS and the median is 2B.
    for i in range(10):
        make(f"peer{i:04d}", 2_000_000_000)
    return make


@pytest.mark.django_db
def test_an_installment_ad_never_reaches_the_board(cohort):
    """1.05B against a 2B median is a 47% "discount" and pure artifact."""
    cohort("instal01", 1_050_000_000,
           description="نقد و اقساط، پیش پرداخت ۵۰ درصد")

    compute_deal_scores()

    assert not DealScoreCache.objects.filter(ad_id="instal01").exists()


@pytest.mark.django_db
def test_a_genuinely_cheap_car_still_reaches_the_board(cohort):
    """The other half of the property: the filter must not empty the board."""
    cohort("cheap001", 1_700_000_000, description="بسیار تمیز، فنی سالم")

    compute_deal_scores()

    row = DealScoreCache.objects.get(ad_id="cheap001")
    assert row.discount_pct == pytest.approx(15.0, abs=0.1)


@pytest.mark.django_db
def test_a_damaged_car_stays_on_the_board(cohort):
    """Condition explains the gap; it does not disqualify the listing."""
    cohort("crash001", 1_500_000_000, description="تصادفی، شاسی سالم")

    compute_deal_scores()

    assert DealScoreCache.objects.filter(ad_id="crash001").exists()


@pytest.mark.django_db
def test_havaleh_is_still_excluded_after_the_special_case_was_removed(cohort):
    """The old rule was `title__startswith("حواله")`. The regex subsumes it."""
    cohort("havale01", 1_100_000_000, title="حواله پژو، 207")

    compute_deal_scores()

    assert not DealScoreCache.objects.filter(ad_id="havale01").exists()


def test_a_thin_mileage_bucket_uses_the_measured_haircut():
    """High-mileage cars used to get no correction because MIN_PEERS starved them."""
    base = FP.Baseline(base=2_000_000_000, peer_count=10,
                       bucket_medians={50_000: (2_000_000_000, 10)})
    adj = base.adjusted(400_000, None, None, {400_000: 0.10})
    assert adj.mileage_basis == "measured"
    assert adj.adjustment == -200_000_000
    assert adj.fair_value == 1_800_000_000


def test_a_thin_condition_band_uses_the_measured_haircut():
    base = FP.Baseline(base=2_000_000_000, peer_count=10,
                       band_medians={"painted": (1_670_000_000, 2)})
    adj = base.adjusted(50_000, "painted", {"painted": 0.165})
    assert adj.band_basis == "measured"
    assert adj.fair_value < 2_000_000_000


@pytest.mark.django_db
def test_a_repainted_car_carries_the_band_that_keeps_it_off_the_board(cohort):
    """Unit of the product: paint is a price, not a discount, so a repainted car
    is compared only with other repainted cars.

    The score itself is now the plain gap to the peer median — that is what the
    card prints beside it, and scoring against something else made the card's
    own arithmetic unverifiable. So a repainted car *is* scored, at whatever it
    is really asking under its cohort, and what keeps it off the recommendation
    board is the band recorded here. `test_api` asserts the routing; this
    asserts the fact the routing reads.
    """
    from apps.core.models import Ad as AdModel
    AdModel.objects.filter(code__startswith="peer").update(body_status="بدون رنگ")
    for i in range(8):
        cohort(f"paint{i:02d}", 1_700_000_000, body_status="کامل رنگ")
    cohort("cleancp1", 1_700_000_000, body_status="بدون رنگ")

    compute_deal_scores()

    painted = DealScoreCache.objects.get(ad_id="paint00")
    clean = DealScoreCache.objects.get(ad_id="cleancp1")
    assert painted.components["condition_band"] == "painted"
    assert clean.components["condition_band"] == "clean"
    # Peers share the band: the repainted car is judged against repainted cars,
    # which all ask 1.7B, so it is no bargain however the clean cohort prices.
    assert painted.peer_median == 1_700_000_000
    assert painted.discount_pct == 0


@pytest.mark.django_db
def test_the_condition_haircut_ladder_cannot_invert(cohort):
    """A worse body condition can never cost less than a better one.

    Each rung is measured from a different pool of cohorts, so nothing in the
    arithmetic enforces the order — and production measured painted at 4.08%
    against structural at 3.47%, discounting a repainted car harder than one
    with a replaced panel.
    """
    ladder = FP._monotone(
        {"clean": 0.0, "cosmetic": 0.0146, "painted": 0.0408, "structural": 0.0347},
        FP.CONDITION_BANDS,
    )
    assert list(ladder.values()) == sorted(ladder.values())
    assert ladder["structural"] == 0.0408  # raised to its predecessor, not refitted
    assert ladder["cosmetic"] == 0.0146    # a rung the data got right is untouched

    # A band nobody could measure stays absent: "no data" must not become "0%".
    assert "structural" not in FP._monotone({"clean": 0.0, "painted": 0.04},
                                            FP.CONDITION_BANDS)

    # Mileage is the same shape and was non-monotonic in three places.
    miles = FP._monotone(
        {0: 0.0, 50_000: 0.0069, 100_000: 0.0027, 150_000: 0.0204,
         200_000: 0.0195, 300_000: 0.0091, 400_000: 0.0325},
        FP.MILEAGE_BUCKETS,
    )
    assert list(miles.values()) == sorted(miles.values())
    assert miles[300_000] >= miles[150_000]


# --- the dynamic top-suggestions window --------------------------------------
#
# Unit level for `percentile` (pure arithmetic); integration for `deal_window`,
# whose whole subject is a percentile over stored rows.


@pytest.mark.parametrize("values,p,expected", [
    ([10], 75, 10),
    ([1, 2, 3, 4], 75, 3),
    ([1, 2, 3, 4], 100, 4),
    ([1, 2, 3, 4], 1, 1),      # never falls off the low end
    ([], 50, 0.0),             # empty is answerable, not a crash
])
def test_percentile_is_nearest_rank(values, p, expected):
    assert FP.percentile(values, p) == expected


def test_peer_distribution_reports_the_band_and_the_tails():
    dist = FP.peer_distribution([100, 200, 300, 400, 500])
    assert dist["median"] == 300
    assert dist["min"] == 100 and dist["max"] == 500
    assert dist["p10"] <= dist["p25"] <= dist["median"] <= dist["p75"] <= dist["p90"]
    assert dist["count"] == 5


def test_peer_distribution_of_nothing_is_empty_not_zeroes():
    """A cohort with no peers has no shape; zeroes would draw one anyway."""
    assert FP.peer_distribution([]) == {}


def test_the_cluster_check_does_not_re_sort_the_group_for_every_price(monkeypatch):
    """percentile() sorts, so calling it per price made the market-wide answer
    (33,000 prices) take a minute. Counted, not timed, so a slow runner cannot
    fail it."""
    calls = []
    real = FP.percentile
    monkeypatch.setattr(FP, "percentile", lambda v, p: calls.append(p) or real(v, p))

    prices = [100] * 60 + [140] * 60
    assert FP.price_clusters(prices) == {
        "gap_from": 100, "gap_to": 140, "below": 60, "above": 60,
    }
    assert len(calls) == 2


@pytest.fixture
def scored(db, cohort):
    """Deal rows at chosen ages and discounts, anchored on the real clock."""
    from django.utils import timezone as djtz

    def make(n, *, days_old, discount):
        now = djtz.now()
        for i in range(n):
            code = f"w{days_old:02d}{discount:04.0f}{i:04d}"
            ad = cohort(code, 2_000_000_000)
            Ad.objects.filter(code=code).update(publish_at=now - timedelta(days=days_old))
            DealScoreCache.objects.create(
                ad=ad, score=discount, discount_pct=discount,
                peer_median=2_000_000_000,
                components={"deal_status": "deal", "peer_count": 11, "confidence": "low"},
            )
    return make


@pytest.mark.django_db
def test_window_widens_until_it_has_enough_candidates(scored):
    """A quiet day must widen the window, not show three cars."""
    scored(5, days_old=1, discount=10.0)     # far below MIN_CANDIDATES
    scored(5, days_old=20, discount=10.0)

    window = FP.deal_window()

    assert window["candidates"] < FP.MIN_CANDIDATES
    # Nothing satisfied the target, so it walked out to the cap rather than
    # settling for day 1's five rows.
    assert window["window_days"] == FP.MAX_WINDOW_DAYS


@pytest.mark.django_db
def test_window_stops_early_once_a_day_carries_the_board(scored):
    scored(FP.MIN_CANDIDATES + 50, days_old=0, discount=10.0)
    scored(50, days_old=25, discount=10.0)

    window = FP.deal_window()

    assert window["window_days"] == 1        # today alone is enough
    assert window["candidates"] >= FP.MIN_CANDIDATES


@pytest.mark.django_db
def test_floor_is_drawn_from_the_batch_not_from_a_constant(scored):
    """The floor tracks what is actually on offer today."""
    scored(100, days_old=0, discount=5.0)
    scored(100, days_old=0, discount=20.0)

    window = FP.deal_window()

    # Three quarters of the batch is at or below 5%, so the 75th percentile
    # lands there — a fixed floor would have shown either everything or nothing.
    assert 5.0 <= window["min_discount_pct"] <= 20.0
    assert window["ceiling_pct"] == FP.TRUSTED_MAX_DISCOUNT


@pytest.mark.django_db
def test_window_ignores_listings_above_the_ceiling(scored):
    """The review band must not drag the floor up behind it."""
    scored(20, days_old=0, discount=10.0)
    scored(200, days_old=0, discount=60.0)

    window = FP.deal_window()

    assert window["min_discount_pct"] <= FP.TRUSTED_MAX_DISCOUNT
    assert window["scored"] == 20


@pytest.mark.django_db
def test_window_answers_on_an_empty_board(db):
    """Cold start: no scores yet. Must return a usable shape, not blow up."""
    window = FP.deal_window()
    assert window["scored"] == 0
    assert window["candidates"] == 0
    assert window["ceiling_pct"] == FP.TRUSTED_MAX_DISCOUNT


@pytest.mark.django_db
def test_rebuilding_the_board_drops_the_cached_window(scored):
    """The window is measured from exactly the rows a rebuild throws away.

    Without the invalidation the page would keep quoting a floor computed from
    deleted scores for up to WINDOW_CACHE_SECONDS after every worker tick.
    """
    from django.core.cache import cache

    scored(10, days_old=0, discount=10.0)
    assert FP.deal_window()["scored"] == 10
    assert cache.get(FP._WINDOW_CACHE_KEY) is not None

    compute_deal_scores()  # drops and rebuilds DealScoreCache wholesale

    assert cache.get(FP._WINDOW_CACHE_KEY) is None
    # And the next reader gets a window measured from the rebuilt board.
    assert FP.deal_window()["scored"] == DealScoreCache.objects.filter(
        discount_pct__gt=0, discount_pct__lte=FP.TRUSTED_MAX_DISCOUNT
    ).count()


@pytest.fixture(autouse=True)
def _episodes_are_trustworthy(settings):
    """Pin the clean-start cutoff behind these fixtures' episode dates.

    Survival only counts episodes started after removal detection became
    reliable (``BAMA_EPISODE_CLEAN_START``). These tests are about the
    Kaplan-Meier arithmetic, not that cutoff, so they opt out of it — the cutoff
    itself is covered by ``test_survival_excludes_episodes_from_the_dirty_era``.
    """
    settings.BAMA_EPISODE_CLEAN_START = "2000-01-01"


@pytest.fixture
def catalog(db):
    brand = Brand.objects.create(slug="peugeot", name_fa="پژو", is_confirmed=True)
    model = Model.objects.create(brand=brand, name_fa="207", is_confirmed=True)
    return {
        "brand": brand, "model": model,
        "variant": Variant.objects.create(model=model, name_fa="پانوراما"),
        "city": City.objects.create(name_fa="تهران"),
        "city2": City.objects.create(name_fa="مشهد"),
    }


def make_ad(catalog, code, *, price=1_000_000_000, mileage=100_000, year=1400,
            city=None, status=Ad.Status.ACTIVE, first_seen=None, last_seen=None):
    """An ACTIVE listing the crawler has just seen.

    `last_seen_at` is relative to the real clock, not to the module's fixed
    `NOW`. An ACTIVE ad last seen at a hardcoded date is a state the crawler
    cannot produce — by the time `NOW` was three days old, `mark_inactive`
    would have moved these to UNVERIFIED — and once confidence began reading
    cohort freshness, that fiction started changing the answers: every fixture
    cohort in the suite aged into "stale" and every confidence badge dropped a
    tier. Tests that want a stale cohort now ask for one explicitly.
    """
    return Ad.objects.create(
        code=code, brand=catalog["brand"], model=catalog["model"],
        variant=catalog["variant"], city=city or catalog["city"],
        year_jalali=year, mileage=mileage, current_price=price, status=status,
        first_seen_at=first_seen or NOW - timedelta(days=30),
        last_seen_at=last_seen or djtz.now(),
        publish_at=first_seen or NOW - timedelta(days=30),
    )


def make_episode(ad, *, started, ended=None, price=None):
    return ListingEpisode.objects.create(
        ad=ad, started_at=started, ended_at=ended,
        first_price=price or ad.current_price, last_price=price or ad.current_price,
    )


# --- Kaplan-Meier -----------------------------------------------------------

def test_kaplan_meier_matches_a_hand_computed_curve():
    """Four listings, delisted on days 1, 2, 3, 4. At each step the survivor
    fraction is 1 - 1/at_risk, so the curve is 3/4, 1/2, 1/4, 0."""
    observations = [R.Observation(days=d, delisted=True) for d in (1, 2, 3, 4)]

    curve = R.kaplan_meier(observations)

    assert curve.survival == pytest.approx([0.75, 0.5, 0.25, 0.0])
    assert curve.median_days() == 2


def test_censoring_is_what_makes_this_different():
    """The property the naive average gets wrong.

    Ten cars: five delisted quickly, five still listed after a long time. The
    naive mean over *finished* listings sees only the fast five and reports a
    small number. The estimator keeps the slow five in the risk set, so survival
    never falls to 0.5 and the honest answer is "we do not know yet".

    This bias is one-directional and worst exactly when it matters: the slower the
    market, the more of it is unfinished and excluded.
    """
    fast = [R.Observation(days=d, delisted=True) for d in (1, 2, 3, 4, 5)]
    slow = [R.Observation(days=90, delisted=False) for _ in range(5)]

    naive = sum(o.days for o in fast) / len(fast)
    curve = R.kaplan_meier(fast + slow)

    assert naive == 3.0, "averaging only the finished listings"
    assert curve.censored == 5
    assert curve.median_days() == 5, "the still-listed cars hold the curve up"
    assert curve.median_days() > naive

    # Push the censoring further and the honest answer stops being a number at
    # all: with most of the market unfinished, survival never reaches 0.5 and
    # anything reported would be extrapolation.
    mostly_open = [R.Observation(days=d, delisted=True) for d in (1, 2, 3)] + [
        R.Observation(days=90, delisted=False) for _ in range(7)
    ]
    assert R.kaplan_meier(mostly_open).median_days() is None


def test_several_listings_leaving_on_one_day_are_one_step():
    """Ties, which is where a per-day estimator is easiest to get wrong.

    Six listings; three leave on day 2 and one on day 5, the other two still up.
    Day 2 has all six at risk, so survival is 1 - 3/6 = 1/2, and day 5 has the
    three that outlived it, so it drops by 1/3 to 1/3. Counting a tied day once
    per listing instead of once per day would produce three separate steps and a
    curve that falls too far.
    """
    observations = (
        [R.Observation(days=2, delisted=True) for _ in range(3)]
        + [R.Observation(days=5, delisted=True)]
        + [R.Observation(days=9, delisted=False) for _ in range(2)]
    )

    curve = R.kaplan_meier(observations)

    assert curve.times == [2, 5]
    assert curve.at_risk == [6, 3]
    assert curve.survival == pytest.approx([0.5, 1 / 3])
    assert curve.median_days() == 2


def test_a_censored_listing_never_counts_as_a_delisting():
    only_open = [R.Observation(days=10, delisted=False) for _ in range(5)]

    curve = R.kaplan_meier(only_open)

    assert curve.delisted == 0
    assert curve.survival == []
    assert curve.median_days() is None


@pytest.mark.django_db
def test_survival_refuses_a_thin_cohort(catalog):
    for i in range(3):
        make_episode(make_ad(catalog, f"thin{i:04d}"), started=NOW - timedelta(days=10))

    result = R.survival(model_id=catalog["model"].pk)

    assert result["available"] is False
    assert result["reason"] == "insufficient_episodes"


@pytest.mark.django_db
def test_survival_reports_the_naive_number_alongside(catalog):
    """Shown, not asserted: the user can see the difference the method makes."""
    for i in range(15):
        ad = make_ad(catalog, f"done{i:04d}", status=Ad.Status.REMOVED)
        make_episode(ad, started=NOW - timedelta(days=20), ended=NOW - timedelta(days=17))
    for i in range(15):
        make_episode(make_ad(catalog, f"open{i:04d}"), started=NOW - timedelta(days=60))

    result = R.survival(model_id=catalog["model"].pk)

    assert result["available"] is True
    assert result["naive_mean_days_finished_only"] == pytest.approx(3.0, abs=0.2)
    assert result["censored"] == 15


@pytest.mark.django_db
def test_very_short_episodes_are_ignored(catalog):
    """A listing that appears and vanishes within hours is far more often a
    posting error or a moderation removal than a car that sold the same morning."""
    for i in range(25):
        ad = make_ad(catalog, f"blip{i:04d}", status=Ad.Status.REMOVED)
        make_episode(ad, started=NOW - timedelta(hours=2), ended=NOW - timedelta(hours=1))

    result = R.survival(model_id=catalog["model"].pk)

    assert result["available"] is False


# --- fair price -------------------------------------------------------------

@pytest.mark.django_db
def test_fair_price_explains_itself(catalog):
    """The reason this replaced a bare score: a number a user can argue with is
    worth more than one they cannot."""
    for i in range(20):
        make_ad(catalog, f"peer{i:04d}", price=1_000_000_000 + i * 1_000_000)
    make_ad(catalog, "target01", price=900_000_000)

    result = FP.fair_price("target01")

    assert result["available"] is True
    assert result["fair_value"] > 0
    assert [c["name"] for c in result["components"]][0] == "cohort_median"
    assert result["gap_pct"] < 0, "asking below fair value"
    assert result["confidence"] in {"low", "medium", "high"}


@pytest.mark.django_db
def test_the_ad_page_headline_is_the_cards_discount(catalog):
    """One Tondar read 21% on its card (vs the peer median) and 19% on its own
    page (vs a mileage-adjusted value). The page now headlines the card's gap."""
    for i in range(20):
        make_ad(catalog, f"peer{i:04d}", price=1_000_000_000 + i * 1_000_000,
                mileage=40_000 + i * 1_000)
    make_ad(catalog, "target01", price=900_000_000, mileage=150_000)

    result = FP.fair_price("target01")
    median = [c for c in result["components"] if c["name"] == "cohort_median"][0]["amount"]
    assert result["median_gap_pct"] == round((900_000_000 - median) / median * 100, 1)
    assert result["median_verdict"] == "below"


@pytest.mark.django_db
def test_fair_price_refuses_a_thin_cohort_rather_than_guessing(catalog):
    make_ad(catalog, "lonely01")

    result = FP.fair_price("lonely01")

    assert result["available"] is False
    assert result["reason"] == "insufficient_peers"


@pytest.mark.parametrize("text,plate", [
    ("صفر خشک، پلاک منطقه آزاد انزلی", "free_zone"),
    ("پلاك اروند دائم، بدون رنگ", "free_zone"),
    ("تاکسی گردشی مدل ۹۶ سالم", "taxi"),
    ("معاوضه با خودروی منطقه آزاد", ""),
    ("پلاک زرد عمومی، تاکسی نیست", ""),
    ("کولر دو منطقه‌ای، تهران منطقه ۲۲، پلاک ملی", ""),
    ("قاب پلاک ارسی اورجینال", ""),
    ("معاوضه دارم بادنا..سورن پلاس...شاهین..منطقه ازاد", ""),
    ("سهل انگاری راننده تاکسی، درب تاکسی به درب سمت راننده خورده", ""),
    (None, ""),
])
def test_plate_class_reads_this_car_not_another_one(text, plate):
    assert plate_class(text) == plate


@pytest.mark.django_db
def test_free_zone_cars_do_not_set_the_price_of_national_ones(catalog):
    """Same trim, year and condition, but a plate that costs 40% less: ten of
    each used to be one group with a median neither kind of car asks."""
    for i in range(10):
        make_ad(catalog, f"nation{i:02d}", price=2_000_000_000 + i * 1_000_000)
        make_ad(catalog, f"freezo{i:02d}", price=1_100_000_000 + i * 1_000_000)
    Ad.objects.filter(code__startswith="freezo").update(description="پلاک منطقه آزاد ارس")

    FP.compute_deal_scores()

    medians = dict(DealScoreCache.objects.values_list("ad_id", "peer_median"))
    assert medians["nation00"] > 2_000_000_000 > 1_200_000_000 > medians["freezo00"]
    national, free = FP.fair_price("nation00"), FP.fair_price("freezo00")
    assert (national["peer_count"], free["peer_count"]) == (10, 10)
    assert national["price_range"]["confidence"] == "normal"
    assert free["plate"] == "free_zone"


@pytest.mark.django_db
def test_few_comparable_cars_give_a_wide_range_marked_low_confidence(catalog, api_client):
    make_ad(catalog, "rare0001", price=5_000_000_000)
    make_ad(catalog, "rare0002", price=1_000_000_000)

    result = FP.fair_price("rare0001")

    # One other car, so its ask +-25%; the car's own ask never enters.
    assert result["fair_value"] is None and result["distribution"] == {}
    assert result["price_range"] == {
        "low": 750_000_000, "high": 1_250_000_000, "count": 1,
        "confidence": "low", "reasons": ["few_peers"],
    }
    rows = {r["code"]: r for r in api_client.get("/api/ads/").json()["results"]}
    assert rows["rare0001"]["price_range"] == result["price_range"]


@pytest.mark.django_db
def test_a_lone_car_borrows_the_next_years_cars_for_a_range_only(catalog):
    make_ad(catalog, "lone1400", price=1_000_000_000, year=1400)
    for i in range(12):
        make_ad(catalog, f"next{i:04d}", price=1_200_000_000, year=1401)

    result = FP.fair_price("lone1400")

    assert result["fair_value"] is None and result["verdict"] == "unknown"
    assert result["price_range"]["reasons"] == ["near_year"]
    assert result["price_range"]["low"] == 900_000_000
    assert result["price_range"]["high"] == 1_500_000_000


@pytest.mark.django_db
def test_fair_price_confidence_tracks_the_evidence(catalog):
    for i in range(10):
        make_ad(catalog, f"few{i:05d}", price=1_000_000_000)
    make_ad(catalog, "subject1", price=1_000_000_000)

    result = FP.fair_price("subject1")

    assert result["confidence"] == "low"
    assert result["peer_count"] == 11


@pytest.mark.django_db
def test_an_outlier_peer_does_not_set_the_fair_value(catalog):
    """Outliers are excluded from the baseline that judges believability — the
    same rule the cohort pass applies, honoured here."""
    for i in range(20):
        make_ad(catalog, f"norm{i:04d}", price=1_000_000_000)
    absurd = make_ad(catalog, "absurd01", price=90_000_000_000)
    Ad.objects.filter(code=absurd.code).update(cohort_flags=["price_outlier_high"])
    make_ad(catalog, "subject2", price=1_000_000_000)

    result = FP.fair_price("subject2")

    assert result["fair_value"] == pytest.approx(1_000_000_000, rel=0.05)


# --- retention --------------------------------------------------------------

@pytest.mark.django_db
def test_depreciation_curve_is_medians_not_a_fitted_line(catalog):
    """Cars lose value fastest early and flatten later, so a straight line
    overcharges high-mileage cars and undercharges low-mileage ones. A table of
    medians assumes no shape at all."""
    for year, price in ((1398, 600_000_000), (1400, 800_000_000), (1402, 1_000_000_000)):
        for i in range(10):
            make_ad(catalog, f"y{year}n{i:03d}", price=price + i * 1_000_000, year=year)

    curve = R.depreciation_curve(catalog["model"].pk)

    assert curve["available"] is True
    assert [p["year_jalali"] for p in curve["points"]] == [1398, 1400, 1402]
    assert curve["points"][0]["pct_of_newest"] == pytest.approx(60.0, abs=1.0)
    assert curve["reference_year"] == 1402


@pytest.mark.django_db
def test_a_thin_year_is_dropped_not_guessed(catalog):
    for i in range(10):
        make_ad(catalog, f"solid{i:04d}", year=1400)
    make_ad(catalog, "sparse01", year=1390)

    curve = R.depreciation_curve(catalog["model"].pk)

    assert curve["available"] is False, "one year with data is not a curve"


@pytest.mark.django_db
def test_survival_excludes_episodes_from_the_dirty_era(catalog, settings):
    """Episodes predating reliable removal detection are not evidence.

    Their end dates record when a sweep happened to finish, not when the car
    left the feed: endings landed on 17 of 39 days in lumps of up to 6,873, and
    every cohort of every model then returned a median of exactly 21.02 days.
    Excluded rather than deleted — they stay for provenance.
    """
    settings.BAMA_EPISODE_CLEAN_START = "2026-08-01"

    # Plenty of episodes, all from before the cutoff.
    for i in range(40):
        ad = make_ad(catalog, f"dirty{i:03d}", status=Ad.Status.REMOVED)
        make_episode(
            ad,
            started=datetime(2026, 7, 1, tzinfo=timezone.utc),
            ended=datetime(2026, 7, 22, tzinfo=timezone.utc),
        )

    result = R.survival(model_id=catalog["model"].pk)

    assert result["available"] is False
    assert result["reason"] == "insufficient_clean_history"
    assert result["n"] == 0
    assert result["excluded_episodes"] == 40
    assert result["clean_start"] == "2026-08-01"


# ==========================================================================
# The deal notifier
# ==========================================================================

@pytest.fixture
def notifier_catalog(db):
    brand = Brand.objects.create(slug="peugeot", name_fa="پژو", is_confirmed=True)
    model = Model.objects.create(brand=brand, name_fa="207", is_confirmed=True)
    return {
        "brand": brand,
        "model": model,
        "variant": Variant.objects.create(model=model, name_fa="پانوراما"),
        "city": City.objects.create(name_fa="تهران"),
    }


@pytest.fixture
def cfg(db):
    settings = NotifierSettings.load()
    settings.enabled = True
    settings.telegram_chat_id = "12345"
    settings.save()
    return settings


def make_scored(notifier_catalog, code, *, discount=30.0, peers=20, price=1_000_000_000,
                model=None, band=None, band_median=None, band_peers=0,
                body_status=""):
    ad = Ad.objects.create(
        code=code, brand=notifier_catalog["brand"], model=model or notifier_catalog["model"],
        variant=notifier_catalog["variant"], city=notifier_catalog["city"],
        year_jalali=1400, mileage=50_000, current_price=price,
        status=Ad.Status.ACTIVE, title="پژو، 207", body_status=body_status,
        first_seen_at=NOW - timedelta(days=1), last_seen_at=NOW, publish_at=NOW,
    )
    return DealScoreCache.objects.create(
        ad=ad, score=discount, discount_pct=discount, peer_median=price * 2,
        components={"deal_status": "deal",
            "peer_count": peers, "confidence": "high",
            "fair_value": price * 2, "price": price,
            "condition_band": band, "condition_band_median": band_median,
            "condition_band_peers": band_peers, "body_status": body_status,
        },
    )


@pytest.fixture(autouse=True)
def _no_real_telegram(monkeypatch):
    """Never touch the network; record what would have been sent."""
    sent = []
    monkeypatch.setattr(N, "send_telegram", lambda text, chat_id: sent.append(text) or True)
    return sent


@pytest.mark.django_db
def test_disabled_notifier_sends_nothing(notifier_catalog, cfg):
    cfg.enabled = False
    cfg.save()
    make_scored(notifier_catalog, "deal0001")

    assert N.notify_deals() == {"enabled": False, "sent": 0, "candidates": 0}
    assert NotifiedAd.objects.count() == 0


@pytest.mark.django_db
def test_a_qualifying_deal_is_announced_once_ever(notifier_catalog, cfg):
    """The anti-noise property. A car that keeps qualifying is one piece of news."""
    make_scored(notifier_catalog, "deal0001", discount=30.0, peers=20)

    first = N.notify_deals()
    second = N.notify_deals()

    assert first["sent"] == 1
    assert second["sent"] == 0, "already announced"
    assert NotifiedAd.objects.count() == 1


@pytest.mark.django_db
def test_a_thin_cohort_is_never_announced(notifier_catalog, cfg):
    """A median over a handful of cars is not evidence of a bargain."""
    make_scored(notifier_catalog, "thin0001", discount=60.0, peers=cfg.min_peers - 1)

    assert N.notify_deals()["sent"] == 0


@pytest.mark.django_db
def test_a_bare_deposit_phrase_ad_is_never_announced(notifier_catalog, cfg):
    """The short form of the down-payment disclaimer, without "اقساط"."""
    row = make_scored(notifier_catalog, "deposit01", discount=60.0, peers=30)
    row.ad.description = "مبلغ فوق پیش پرداخت است"
    row.ad.save(update_fields=["description"])

    assert N.notify_deals()["sent"] == 0


def test_toman_never_uses_the_old_tenfold_divisor():
    assert N.toman(2_200_000_000) == "2.20B"
    assert N.toman(220_000_000) == "220M"


@pytest.mark.django_db
def test_a_shallow_discount_is_never_announced(notifier_catalog, cfg):
    make_scored(notifier_catalog, "weak0001", discount=cfg.min_discount_pct - 1, peers=30)

    assert N.notify_deals()["sent"] == 0


@pytest.mark.django_db
def test_price_bounds_scope_the_notifier(notifier_catalog, cfg):
    cfg.price_min = 2_000_000_000
    cfg.price_max = 5_000_000_000
    cfg.save()
    make_scored(notifier_catalog, "cheap001", price=1_000_000_000)
    make_scored(notifier_catalog, "inband01", price=3_000_000_000)
    make_scored(notifier_catalog, "dear0001", price=9_000_000_000)

    N.notify_deals()

    assert set(NotifiedAd.objects.values_list("ad_id", flat=True)) == {"inband01"}


@pytest.mark.django_db
def test_model_scope_restricts_to_chosen_models(notifier_catalog, cfg):
    other = Model.objects.create(
        brand=notifier_catalog["brand"], name_fa="206", is_confirmed=True
    )
    cfg.model_ids = [other.pk]
    cfg.save()
    make_scored(notifier_catalog, "wanted01", model=other)
    make_scored(notifier_catalog, "ignored1")

    N.notify_deals()

    assert set(NotifiedAd.objects.values_list("ad_id", flat=True)) == {"wanted01"}


@pytest.mark.django_db
def test_a_failed_send_is_retried_next_tick(notifier_catalog, cfg, monkeypatch):
    """Recording on a failed send would swallow the listing forever."""
    monkeypatch.setattr(N, "send_telegram", lambda text, chat_id: False)
    make_scored(notifier_catalog, "deal0001")

    result = N.notify_deals()

    assert result["candidates"] == 1
    assert result["sent"] == 0
    assert NotifiedAd.objects.count() == 0, "not marked as sent"


@pytest.mark.django_db
def test_dry_run_reports_without_sending(notifier_catalog, cfg, _no_real_telegram):
    make_scored(notifier_catalog, "deal0001")

    result = N.notify_deals(dry_run=True)

    assert result["candidates"] == 1
    assert result["sent"] == 0
    assert _no_real_telegram == []
    assert NotifiedAd.objects.count() == 0


@pytest.mark.django_db
def test_one_run_cannot_flood_the_chat(notifier_catalog, cfg):
    """A lowered threshold or a fresh install must not dump the board at once."""
    for i in range(N.MAX_PER_RUN + 5):
        make_scored(notifier_catalog, f"deal{i:04d}")

    assert N.notify_deals()["sent"] == N.MAX_PER_RUN


@pytest.mark.django_db
def test_message_names_the_evidence(notifier_catalog, cfg, _no_real_telegram):
    """A ping the reader cannot judge is a ping they learn to ignore."""
    make_scored(notifier_catalog, "deal0001", discount=30.0, peers=20)

    N.notify_deals()

    text = _no_real_telegram[0]
    assert "30% below fair value" in text
    assert "20 cars" in text
    assert "high confidence" in text


@pytest.mark.django_db
def test_message_quotes_the_median_for_this_car_s_own_damage_band(
    notifier_catalog, cfg, _no_real_telegram,
):
    """The cohort median pools every condition; the band median does not.

    A repainted car 30% under its cohort is often only a few percent under
    other repainted cars, and without both numbers the reader cannot tell those
    two situations apart — which is the difference between a find and a wasted
    evening. `peer_median` alone was the whole message before this.
    """
    make_scored(notifier_catalog, "deal0001", discount=30.0, peers=20,
                band="painted", band_median=1_800_000_000, band_peers=13,
                body_status="کامل رنگ")

    N.notify_deals()

    text = _no_real_telegram[0]
    assert "repainted" in text          # the band, in words the reader knows
    assert "کامل رنگ" in text            # and as the listing page itself says it
    assert "13 similar" in text
    assert "1.80B" in text              # the band's own median
    assert "2.00B" in text              # still shows the cohort median beside it


@pytest.mark.django_db
def test_a_thin_damage_band_is_not_given_a_median(
    notifier_catalog, cfg, _no_real_telegram,
):
    """Three cars is not "what these go for". Say so rather than inventing it."""
    make_scored(notifier_catalog, "deal0001", discount=30.0, peers=20,
                band="structural", band_median=1_800_000_000, band_peers=3,
                body_status="کاپوت تعویض")

    N.notify_deals()

    text = _no_real_telegram[0]
    assert "too few to quote a median" in text
    assert "1.80B" not in text


@pytest.mark.django_db
def test_a_scraped_title_cannot_write_markup_into_the_message(
    notifier_catalog, cfg, _no_real_telegram,
):
    """Titles come from bama.ir and the message is sent `parse_mode=HTML`.

    Two failures in one. Telegram answers 400 "can't parse entities" to an
    unrecognised tag and neither channel records a delivery it did not confirm,
    so a single such listing on the board makes the operator feed retry the same
    doomed message every tick. And the seller who wrote the title chose the
    markup — `<a href=...>` in a title was their link inside our alert.
    """
    row = make_scored(notifier_catalog, "deal0001", discount=30.0, peers=20)
    row.ad.title = '<a href="https://evil.example">پژو 206</a> & کم کارکرد'
    row.ad.save(update_fields=["title"])

    N.notify_deals()

    text = _no_real_telegram[0]
    assert "<a href=" not in text
    assert "&lt;a href=" in text
    assert "&amp; کم کارکرد" in text
    # The <b> the message itself writes is still real markup.
    assert text.startswith("<b>30% below fair value</b>")


@pytest.mark.django_db
def test_settings_endpoint_round_trips(staff_client, db):
    # Staff: the notifier is a site-wide singleton, so the endpoint is
    # operator-only. See test_api.test_only_staff_may_touch_the_notifier.
    resp = staff_client.patch(
        "/api/notifier-settings/",
        data={"enabled": True, "min_discount_pct": 25, "min_peers": 12},
        content_type="application/json",
    )

    assert resp.status_code == 200
    assert resp.json()["min_discount_pct"] == 25
    assert NotifierSettings.load().enabled is True


@pytest.mark.django_db
def test_settings_endpoint_rejects_a_peer_floor_below_the_engines(staff_client, db):
    resp = staff_client.patch(
        "/api/notifier-settings/",
        data={"min_peers": 3},
        content_type="application/json",
    )

    assert resp.status_code == 400
    assert "min_peers" in resp.json()


@pytest.mark.django_db
def test_settings_stay_a_singleton(db):
    NotifierSettings.load().save()
    NotifierSettings(min_peers=30).save()

    assert NotifierSettings.objects.count() == 1


@pytest.mark.django_db
def test_an_installment_ad_is_never_announced(notifier_catalog, cfg):
    """The audit's headline failure, as a regression test.

    74% of the top 200 board rows were installment listings advertising a down
    payment, and the notifier orders by discount — so these were the first
    messages a user would ever have received. Gated on the read side too because
    the cache is rebuilt on a schedule and can serve a stale row.
    """
    row = make_scored(notifier_catalog, "instal01", discount=48.0, peers=30)
    row.ad.description = "فروش خودرو به صورت نقد و اقساط، پیش پرداخت ۵۰٪"
    row.ad.save(update_fields=["description"])

    assert N.notify_deals()["sent"] == 0
    assert NotifiedAd.objects.count() == 0


@pytest.mark.django_db
def test_message_states_the_price_in_the_right_magnitude(notifier_catalog, cfg, _no_real_telegram):
    """This divided by 10_000_000 and labelled it "M", understating 10x.

    A 2.2B toman car was announced as "220M toman" while the same car read
    "2.20B" on the board it came from.
    """
    make_scored(notifier_catalog, "deal0042", discount=25.0, peers=30, price=2_200_000_000)

    N.notify_deals()

    (text,) = _no_real_telegram
    assert "2.20B toman" in text
    assert "220M" not in text


# --- what counts as a deal ---------------------------------------------------

def _row(code, price, *, age=1, km=50_000, flags=()):
    return {"code": code, "model_id": 1, "variant_id": 1, "year_jalali": 1402,
            "condition_band": CLEAN, "current_price": price, "mileage": km,
            "price_set_at": NOW - timedelta(days=age), "cohort_flags": list(flags)}


def _market(n=20):
    # A tight group: 1.00B to 1.19B, typical mileage 40-60k km.
    return [_row(f"p{i}", 1_000_000_000 + i * 10_000_000, km=40_000 + i * 1_000)
            for i in range(n)]


@pytest.mark.django_db
def test_a_fresh_typical_car_below_most_peers_is_a_deal():
    v = FP.assess_deals([*_market(), _row("x", 990_000_000)], now=NOW)["x"]
    assert v["deal_status"] == "deal" and v["deal_reasons"] == []
    assert v["cheaper_than_pct"] == 100


@pytest.mark.django_db
@pytest.mark.parametrize("row, reason", [
    (_row("x", 990_000_000, age=40), "stale_price"),
    (_row("x", 990_000_000, km=5_000), "atypical_mileage"),
    (_row("x", 600_000_000), "beyond_spread"),
    (_row("x", 990_000_000, flags=["suspect_misfiled"]), "suspect_misfiled"),
])
def test_an_explained_gap_goes_to_check_with_its_reason(row, reason):
    v = FP.assess_deals([*_market(), row], now=NOW)["x"]
    assert v["deal_status"] == "check" and reason in v["deal_reasons"]


@pytest.mark.django_db
def test_a_0km_car_with_paint_is_not_a_deal_against_new_cars(catalog):
    """A 1405 Tara listed at 0 km, «سر شاسیها رنگ», reached the board at 14% off
    new cars. Its paint explains the gap, so it goes to review."""
    ad = make_ad(catalog, "x", mileage=0)
    ad.body_status = "دو لکه رنگ"
    ad.save(update_fields=["body_status"])

    v = FP.assess_deals([*_market(), _row("x", 990_000_000)], now=NOW)["x"]
    assert v["deal_status"] == "check" and "not_new" in v["deal_reasons"]


@pytest.mark.django_db
def test_stale_peers_are_not_the_yardstick():
    # Old asks are left out of the group, which leaves it too small to judge.
    peers = [{**r, "price_set_at": NOW - timedelta(days=60)} for r in _market()]
    assert FP.assess_deals([*peers, _row("x", 990_000_000)], now=NOW) == {}


@pytest.mark.django_db
def test_cars_at_or_above_p25_are_not_judged():
    assert "p10" not in FP.assess_deals(_market(), now=NOW)


@pytest.mark.parametrize("text", [
    "خرج داره، از قیمت کم کردم", "پلاک منطقه آزاد", "موتور خراب", "ماشین تصادفی است",
    "گیربکس تعویض شده", "موتور نیاز به تعمیر دارد", "نیمه فول، بدون سانروف",
])
def test_red_flags_catch_what_explains_a_low_price(text):
    assert red_flags(title="", description=text, body_status="بدون رنگ")


@pytest.mark.parametrize("text", [
    "بدون تصادف", "بی ایراد و سالم", "هیچگونه تعمیری نداشته", "رنگ سفید، فنی سالم",
    "تعمیر نداره", "بدون رنگ و بدون تصادف", "بدون رنگ و تصادف", "هشدار تصادف و دوربین ۳۶۰",
    "فنی به شرط کارشناسی", "بدون کوچکترین ضربه و تصادف", "بدون لیسه و صافکاری",
    "تعویض روغن گیربکس", "چپی و تصادفی نیست", "خدمات تعویض پلاک",
    "روغن موتور تعویض شده", "نه چپی بوده نه تصادفی", "انتقال با وکالت", "تملیکی نیست",
    "موتور تعمیر اساسی شده",
])
def test_red_flags_ignore_denials_and_colour(text):
    assert not red_flags(title="", description=text, body_status="بدون رنگ")


def test_prose_paint_on_a_no_paint_ad_is_a_red_flag():
    assert red_flags(description="یک لکه رنگ دارد", body_status="بدون رنگ")
    assert not red_flags(description="یک لکه رنگ دارد", body_status="یک لکه رنگ")


def test_the_range_says_how_many_of_its_asks_are_old():
    now = djtz.now()
    dist = FP.peer_distribution([100, 110, 120, 130],
                                set_at=[now, now, now - timedelta(days=45), None])
    assert dist["old_price_pct"] == 33
    assert FP.peer_distribution([100, 110, 120])["old_price_pct"] is None


def _price_set_at(code):
    return FP.price_set_rows(Ad.objects.filter(code=code)).values_list(
        "price_set_at", flat=True).get()


@pytest.mark.django_db
def test_a_payment_terms_change_does_not_refresh_the_price_date(cohort):
    ad = cohort("terms001", 1_800_000_000)
    old, new = NOW - timedelta(days=40), NOW - timedelta(days=2)
    PriceObservation.objects.create(ad=ad, observed_at=old, price=1_800_000_000, fingerprint="a")
    PriceObservation.objects.create(ad=ad, observed_at=new, price=1_800_000_000,
                                    installments=12, fingerprint="b")
    assert _price_set_at("terms001") == old


@pytest.mark.django_db
def test_a_new_amount_sets_a_new_price_date(cohort):
    ad = cohort("repri001", 1_800_000_000)
    old, new = NOW - timedelta(days=40), NOW - timedelta(days=2)
    PriceObservation.objects.create(ad=ad, observed_at=old, price=1_900_000_000, fingerprint="a")
    PriceObservation.objects.create(ad=ad, observed_at=new, price=1_800_000_000, fingerprint="b")
    assert _price_set_at("repri001") == new


@pytest.mark.django_db
def test_a_chain_of_unchanged_reposts_keeps_the_oldest_price_date(cohort):
    a = cohort("chainA01", 1_800_000_000)
    b = cohort("chainB01", 1_800_000_000, reposted_from=a)
    cohort("chainC01", 1_800_000_000, reposted_from=b)
    Ad.objects.filter(code="chainA01").update(first_seen_at=NOW - timedelta(days=60))
    rows = list(FP.price_set_rows(Ad.objects.filter(code="chainC01"))
                .values("code", "current_price", "price_set_at", "reposted_from_id"))
    FP.inherit_repost_price_dates(rows)
    assert rows[0]["price_set_at"] == NOW - timedelta(days=60)


@pytest.mark.django_db
def test_a_rule_that_opts_into_review_receives_checked_listings(notifier_catalog):
    row = make_scored(notifier_catalog, "check001")
    row.components["deal_status"] = "check"
    row.save()
    opted_in = {r.ad_id for r in N.matching_deals(min_discount_pct=10, min_peers=8,
                                                   exclude_review=False)}
    strict = {r.ad_id for r in N.matching_deals(min_discount_pct=10, min_peers=8,
                                                 exclude_review=True)}
    assert "check001" in opted_in and "check001" not in strict


@pytest.mark.django_db
def test_high_mileage_explains_a_low_price():
    assert "x" not in FP.assess_deals([*_market(), _row("x", 990_000_000, km=250_000)], now=NOW)


@pytest.mark.django_db
def test_an_old_price_the_market_has_since_overtaken_is_not_cheap_today():
    old = _row("x", 990_000_000, age=40)
    assert "x" not in FP.assess_deals([*_market(), old], now=NOW, market=lambda day: 1.10)
    still = FP.assess_deals([*_market(), old], now=NOW, market=lambda day: 1.0)["x"]
    assert still["deal_reasons"] == ["stale_price"]


def test_zero_km_cars_are_their_own_peer_group():
    from apps.core.quality import peer_band
    assert peer_band("بدون رنگ", 0) == "new"
    assert peer_band("بدون رنگ", 12_000) == CLEAN


@pytest.mark.parametrize("text,flagged", [
    ("شاسی جلو سمت راننده ضربه و بکس", True),
    ("سر شاسی ضربه خورده است", True),
    ("شاسی خوردگی داره", True),
    ("شاسی ها پلمپ بدون ضربه", False),
    ("شاسی ها سالم پوسته سقف سالم", False),
    ("شاسی و سینی سالم فنی", False),
    ("شاسی ضربه ندارد", False),
])
def test_chassis_damage_in_free_word_order(text, flagged):
    from apps.core.quality import red_flags
    assert red_flags(description=text) is flagged
